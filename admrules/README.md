# admrules

Administrative rules pipeline package for `target=admrul`.

Scope:

- `api_client.py`: `admrul` and `admrulOldAndNew` API wrappers.
- `cache.py`: raw history detail XML cache under `.cache/admrule/`.
- `checkpoint.py`: resumable page/detail checkpoint.
- `fetch_cache.py`: `history=True` / `nw=2` history list and detail cache fetch loop.
- `converter.py`: raw XML to Markdown/frontmatter.
- `render_spec.md`: path and frontmatter rendering contract mirrored by the Rust compiler.
- `byls_metadata.py`: attachment metadata helpers.
- `snapshot.py`: source-current selection and final tree reconciliation.
- `validate.py`: frontmatter, binary files, and current source coverage.

The default fetch omits `knd` and collects all rule types with `nw=2`.
An explicit `--knd` restricts a probe to the requested types.
The collector discards an incomplete scan and restarts from page one on short pages,
duplicate serials within a query or changing totals. Repeated inconsistencies stop the run.
If a search page contains malformed XML, the collector requests that page once more.
The service sometimes echoes single quotation marks as `&lsquo;` and `&rsquo;`.
Only the exact `키워드` echo of the supplied query can use this spelling.
Result fields are parsed strictly. Search highlights such as
`009<strong class="tbl_tx_type">6</strong>2` yield the complete issue number
`00962`. The collector joins the surrounding text and the highlighted text
without interpreting markup inside CDATA. Other nested elements stop collection
with the page and field name. Detail XML is unchanged.
A full successful fetch moves XML absent from both lists and the verified current selection into `admrule/retired/` after saving the selection.
Python and Rust retain this XML in publication history. Active XML takes precedence for duplicate serials.
The cache analyzer includes archived XML with the same precedence.
Failed or partial fetches do not archive XML.
Detail responses must contain the requested serial before they replace cached XML.

The raw cache preserves the exact response bytes. The Python and Rust readers
interpret a NUL-only CDATA field at `AdmRulService/별표/별표단위/별표제목` as an
empty title. The collector checks the identity, listing metadata and article
text before caching this response. Mixed text or NULs elsewhere fail parsing.
The `recovered` counter is a subset of `fetched`.

Two identical HTTP 200 XHTML responses containing the service's XML parsing
error on the first two received responses can identify an upstream failure.
Failed transfers without a response count against quota but cannot confirm an error. A full
refresh with `--published-repo` can record this under `unresolved_history`
only for an uncached, unpublished history row absent from the current list
and previous selection. Another live detail from the same agency and issue
date must match its listing. If verification fails, collection stops before
snapshot replacement or pruning. Limited runs and daily windows cannot
classify new failures. Other HTML, timeouts and HTTP errors follow normal
retry and failure handling.

The collector keeps unresolved history out of the detail cache and clears any stale
completion markers for these rows after the snapshot succeeds. Each full
refresh retries it, including the daily cache refresh and the weekend action.
Before caching a fetched history revision, the collector checks the requested
serial and the rule ID supplied by the history listing. A mismatched or absent
ID in the detail cannot clear a pending revision when the listing supplies an ID.
The review report still lists pending serials under `listed_without_xml`.

Each newly verified entry in `unresolved_history` includes the error page's
`sha256` and the matching agency/date probe's `control_serial`. Older entries
without these fields remain readable. The Actions summary links to the affected
revision and identifies the control. A matching digest alone cannot defer a row.

For example, on 2026-12-25 the public detail viewer reported an unmatched
`<NULL>` element for revisions [2000000002205](https://www.law.go.kr/LSW/admRulLsInfoR.do?admRulSeq=2000000002205),
[2100000001014](https://www.law.go.kr/LSW/admRulLsInfoR.do?admRulSeq=2100000001014)
and [2100000001016](https://www.law.go.kr/LSW/admRulLsInfoR.do?admRulSeq=2100000001016).
The detail API returned only an error page. There were no source XML bytes
to repair locally. This differs from NUL bytes inside an otherwise available annex.

When XML parsing fails, the collector logs the lookup identifier or page, parser position if available,
byte count, SHA-256, apparent response format and error code. It omits the response text and search term.
It retries the same detail once. If both responses are malformed for a listed current revision,
it can use the rule ID lookup below. The same cross-check applies after transport retries,
HTTP 404 or selected server errors and a repeated upstream XML error page. Authentication
failures and rate limits do not trigger an alternate lookup. A historical revision cannot
use a current ID lookup to supply its text.
A subsequent no-match or upstream error page cannot confirm withdrawal.

If a cached detail fails parsing, has the wrong root element or belongs to another serial or listed rule ID, the collector requests it again.
It preserves the invalid bytes under `admrule/superseded/{serial}/` before storing the verified response.
A different rule identity or loss of a previously available current body blocks replacement.

The collector handles an explicit no-match XML response separately.
It waits and requests the same serial again. A valid second response follows the normal validation and cache path.
After two explicit no-matches for a listed serial, the collector can query the [detail API](https://open.law.go.kr/LSO/openApi/guideResult.do?htmlName=admrulInfoGuide) by rule ID (`LID`).
It accepts only a current detail with content, the requested serial, the same rule ID and issue date, and matching issue metadata from the listing.
The comparison ignores surrounding whitespace without changing the stored XML.
For a joint issuance the two lists of agencies and numbers must have equal lengths and no empty values.
The agency and issue number in the detail must match the first pair in the listing.
A different revision cannot populate the requested serial's cache or checkpoint.
If either inventory still lists an unresolved revision, the collector reads both lists again and forces a live check of each disputed serial still present.
It waits 30 seconds before restarting and allows one further restart after 30 minutes for a repeated missing serial or 90 seconds for a different one.
Persistent disagreement without the evidence described below stops collection
before replacing the snapshot or archiving XML.
Transport errors, malformed responses, and unexpected serials cannot confirm withdrawal.

`import_admrules.py` writes revisions in `발령일자`, `행정규칙일련번호`, path order.
The rule identity is `행정규칙ID`, falling back to `행정규칙일련번호` only when
the ID is missing. Repeal codes `200404` and `200410` delete the latest file
for that identity. `200407` (`폐지제정`) writes a replacement body.
If the code is absent, the converter compares the exact names `폐지` and `타법폐지`.
Earlier text remains in Git history.

## Current selection

A full fetch also collects `nw=1` without a date or kind filter.
This response includes historical rows, so only rows marked `현행` select a current revision.
Explicit repeals are recorded as exclusions.
While the current list still selects a predecessor, both inventories can supply a later repeal.
The collector checks that its issue and effective dates have arrived in Korea and requests both details again.
It excludes a sole listed predecessor when both details say `N`, the sole competing revision confirms
the listed repeal and dates, and both identifiers match their listings. The exclusion records the
repeal serial and the predecessor in `listed_serial`. A live `Y` on the predecessor retains it.
An unavailable repeal or a conflicting detail stops the update before the selection is replaced.
The pipeline saves `.cache/admrule/current_snapshot.json` after all selected details are available.
Its schema contains `schema_version: 1`, `observed_on` (KST date), `rules` (ID to serial), `excluded`, `supplemental`, and `conflicts`, plus `unresolved_history` when pending.
A missing search row does not prove repeal.
The pipeline rechecks absent candidates whose latest cached detail says `Y`.
It retains a candidate if the live detail still says `Y` and records this discrepancy in `supplemental`.
Daily updates recheck these retained rules even outside the publication window.
If the current list omits a rule, the pipeline probes its live detail.
Only repeated explicit no-matches for an unlisted candidate can add `live_detail_no_result` to `excluded`.
Daily updates check the unfiltered history before accepting such exclusions outside the publication window.
It preserves cached XML and publication history and retries the excluded detail on later runs.
This exclusion does not establish legal repeal.
A published current entry can disappear from the detail service before the inventories
replace its serial. During a snapshot recheck, two explicit no-matches can identify
a reissue of the same issuance. This requires a sole current listing, a published
serial with cached current content, and a higher serial confirmed by identical
`LID` and `ID` responses. The rule ID, name, agency, number, issue date, effective
date and revision code must all be present and agree across the listing and both
details. Both dates must have arrived. Conflicting cached bytes, NULs, and XML
parse errors cannot establish a reissue. Each serial retains its own original XML.
The snapshot records `reissued_current_revision` and rechecks the selection on
subsequent runs while the inventories catch up.
A previously published earlier issue can also become current again while the
sole current listing still names an unavailable revision. After two explicit
no-matches, the collector requires identical current XML by rule ID (`LID`),
serial (`ID`) and title (`LM`). Both issues must be published, with the same
rule ID, agency and type. Titles must match except for the verified ministry
prefix change described below. The earlier issue must have earlier issue
and effective dates. Its previous XML must match byte for byte except for
`현행여부` changing from `N` to `Y` and a generation date newer than both
originals and no later than the observation date. A cached `Y` from before the
listed revision's generation date can miss that entire transition. In that
case only the generation date may differ. For an adjacent single-agency issue
with the same title, a complete history search must pair the two issuances on the
listing's generation date, with the earlier one historical and the later one current.

If several later issues of the same title disappeared, each intermediate
issue must also be published and have a cached current XML matching the
history. Its original generation date must match the date on which its
predecessor became historical. Serials, issue dates and effective dates must
increase together. Each transition must fall between the next issue date and
that issue's inventory generation date. Two direct lookups of every intermediate
serial must explicitly report no result. A returned detail or an inconclusive
response blocks restoration. The collector keeps every intervening issuance.

When only the parenthesized ministry prefix changed, both title searches must
return the same complete history for the ID. The ministry prefixes must match
the respective type labels and the current prefix must name the listed agency.
The cached `Y` must predate the later issuance. The two issues must be consecutive
at the end of that history, with one current row. The earlier issue's historical
row must have been generated between the later issue date and its listing date,
inclusive. The title lookup for the restored XML uses the earlier title.

An earlier joint issuance with an unchanged title can also have a separate
history generation date. The same adjacency and date checks apply. Lists of
agencies, issue numbers and type labels must align, with distinct agencies
and a common rule type. The first agency and number must match the detail.
The first issuing ministry's historical name, type and number must match the
opening line of the amendment text in the original XML.

The collector preserves the prior bytes under `superseded/` and records
`restored_current_revision`.
It rechecks the original listing and the evidence on later runs. A different
current tree still requires a separate rebuild. Both issue events remain intact.
On a list restart the snapshot step retries published current rows so it can
verify an alternate serial. Unpublished or historical rows still require a
successful fetch of their own serial.

When a published enactment has no matching detail by serial (twice), rule ID
or title, the collector may keep the already published text. Both current and
history searches by title must each return only the same current enactment,
with no conflicting issuance in the collected history. The cached current XML
must match the listing, including the generation date, and reproduce the
published file byte for byte. The snapshot records `listed_detail_unavailable`
and the job summary lists the affected IDs. This does not confirm a live
detail. Subsequent daily and cache runs retry it even outside the date window.
The conflict clears after a successful fetch. A missing or different file,
an unpublished issue or an ambiguous response cannot pass this check.
Other unresolved no-matches for listed current rules still stop the update.
API errors or unexpected response roots stop this recheck without replacing the selection.
`conflicts` records selected rows whose detail still says `N` without a confirmed repeal.
The selection follows the API classification. It does not infer legal validity from an effective date alone.
If the current list selects an older revision than the history list, previous snapshot, or published tree, the pipeline rechecks the competing details before saving a snapshot.
A unique live current revision can replace the listed revision once its effective date has arrived.
The current inventory (`nw=1`) can still mark a newly effective issue as `연혁`.
The collector checks these rows outside the daily issue window too, regardless of issue order.
When an issue takes effect after the listed predecessor, both sets of dates must match the inventory
and only one detail may be current. If the rule has no current listing, the collector rechecks the
effective issue even when its cached detail says `N`. A future history row cannot enter the
selection through a cached `Y`. To select a newly effective issue, the serial lookup (`ID`) must
match its listing and return the same current XML as the rule lookup (`LID`).
The rebuild preserves the original issue order and records the change in the final current tree.
When the sole listed detail says `N`, a run with the published repository checks `LID` if there are no later candidates or all of them explicitly returned no result.
If `LID` names a serial that just returned no result, the collector restarts the source check before making a selection.
A successor missing from both inventories must have a later issue date, an effective date reached in Korea, current status `Y`, and content.
The serial lookup (`ID`) must return identical XML. A conflicting cached identity, an unverified NUL repair or an ambiguous response stops the selection.
When both detail lookups mark an already issued revision `Y` before its effective date,
the collector keeps the sole current listing and records `current_list_detail_disagreement`.
It logs the confirmed serial and effective date. A future revision enters history through
the regular inventories, never through this current-selection fallback.
The daily import includes newly confirmed current serials even when the inventories lag behind.
A newer revision that explicitly returns no result remains in cached history and is recorded in `excluded`.
If every later candidate returns that response, the sole current listing has the same priority as it would on a fresh runner.
Its live detail must still match the ID and serial. A live `N` is recorded as `current_list_detail_disagreement`.
If a later detail is available but none of the competing details is current, the update stops.
If an omitted ID's serial is now assigned to a different ID, the selection records the reassignment only when the live status agrees with the selected revision for that new ID.
The older revision can stay current when the live details confirm that selection.
An ambiguous result stops the update before replacing the snapshot.
The pipeline records a corrected selection as `older_current_list_revision` in `conflicts`.

Full rebuilds preserve publication history, then materialize this selection.
If the final tree differs from the history tip, the rebuild records the complete adjustment in one commit dated on the observation day.
A full Python rebuild with `--commit` requires a fresh Git repository.
A repeal whose predecessor is absent still creates a publication commit, with no file changes.

The daily cache refresh reads the published branch history and requests missing XML for previously published serials absent from the list. Recovered XML moves to `retired/` during pruning. Keep the previous Git tip under an archive ref to preserve historical revisions whose detail endpoint returns no result.
When the published branch is available, both collection and daily import recheck cached historical revisions that have never been published. This includes future issues marked `연혁` even in `nw=1`. A failed recheck cannot publish a stale cached copy. Previously published revisions retain their original Git blobs.
A future revision remains in history while the selected earlier revision remains in `HEAD`.
A full Git rebuild requires the snapshot. When only rendering old XML or running a limited probe, the output shows publication history. A cached `현행여부=N` is an observation about the revision, not a dated repeal. Only explicit repeal revisions delete a document during replay. Pass `--published-repo` to the full cache fetch to compare the selection and body with the existing checkout.
Limited compiler probes do not apply the full snapshot.
Full Python imports validate the snapshot and its selected details before they write files.
Both implementations require a canonical `YYYY-MM-DD` observation date.
New snapshots include `required_body_ids`, the selected IDs whose text or original document attachments must remain available.
The pipeline retains this requirement while an ID remains selected.
Python import and Rust compilation stop before output if these IDs provide neither text nor original document attachments.
When the entire API body is an instruction to click the site's attachment button, only the original file links satisfy this check. A notice alongside actual provisions leaves the text intact.
The publication validator also rejects `parsing-failed` for these IDs.
Old snapshots without this field remain readable. Regenerate them with the pipeline before recovery.
Rules without source text or original document attachments from the start can retain their existing notice.

Daily updates collect this selection beyond the 14-day publication window.
They refresh a selected cached detail if its `현행여부` remains `N`.
If a selected ID differs from its cached detail, the pipeline refreshes that detail.
If the refreshed ID still differs, the pipeline stops before it saves the selection.
Before publication, daily updates compare each selected cached document with the published document.
If the text differs, the document is missing or the list shows changed issue metadata, they fetch the selected detail again, including cached `Y` records.
The daily and full collectors discard inconsistent list pages and restart from page one after 30, 90 and 180 seconds at most. They allow one separate immediate restart for conflicting detail observations. Persistent inconsistencies stop the run. The previous selection supplies the original ID even if an attempted refresh has already changed its XML.
A failed fetch or identity mismatch stops the update before publication.
A lost body stops the update if the published document previously contained text or original document attachments.
The update reports the additional published-body detail checks as `snapshot_refetched`.
The daily update tests new revisions in a detached worktree and fast-forwards only if the resulting files match the verified selection.
If a historical backfill, activation, withdrawal, or correction requires a different tree, the daily update reports `rebuild required`.
The Actions job passes `--review-dir` with a fresh directory and explicitly withholds publication on this condition.
On weekdays a failed incremental comparison triggers a full source check in the same run.
On Saturday and Sunday in Asia/Seoul the job starts with that check to detect late historical filings outside the 14-day window.
The full check reads both lists, fetches missing historical XML and verifies every selected detail against the live service even if the published document, list metadata and cached XML still agree. This catches changes to the body or attachments under an existing serial.
It checks the request budget for uncached details and current rows after pagination. Current status disagreements reflect the refreshed detail.
The administrative rule and cache refresh workflows use the same daily ledger and 300,000-request budget. Both reserve 30% headroom. This is an operational limit, not a published service quota.
Each live detail request counts once per HTTP attempt, including retries and no-match confirmations. Cache hits do not consume this budget.
Both workflows space administrative rule requests at least 0.2 seconds apart across workers to limit connection bursts during full verification.
The job retries incremental publication against the verified inventory. If the comparison still fails, it builds a separate candidate immediately and reports the differences from that second comparison. A failed source check stops the job before candidate creation.
Both paths reject unexplained gaps in the verified inventory. Only unpublished, non-current revisions recorded in `unresolved_history` for a confirmed upstream XML error can await a later fetch. Every other new serial must produce a revision.
The cache and publication jobs share a full checkout. Before cloning, the builder rejects shallow history and checks for missing objects. It refetches the exact published revision without a filter if a previous partial checkout omitted historical blobs. A second inventory must confirm completeness.
The candidate reuses the published issue messages, dates and Git blobs, inserts new issues in publication order and projects the verified current tree in at most one final commit.
A documentation commit with the `docs(admrules)` scope may update only `README.md`. The builder carries the published README into the final tree without counting it as an issuance. Mixed changes stop the rebuild.
Only serials in the latest inventory or independently verified current selection can enter the published history for the first time. The review lists cached serials outside both sets and the published history in `unlisted_unpublished_serials`. These XML files remain available for offline archival builds. Previously published revisions remain in the candidate even if the source withdraws them.
This preserves the original text of a serial even after a correction to its XML.
Validation checks all events, selected IDs, paths, bodies and Git object integrity before upload.
The `admrule-candidate` artifact holds a report and a Git bundle based on the recorded publication SHA.
Before upload, the pipeline restores the bundle in a separate bare clone of the published checkout and verifies the candidate SHA and object connectivity.
After upload, the workflow links the artifact in the job summary and fails the job to signal that publication was withheld. The push step only runs for unrestricted updates without a review. An unchanged, matching publication still succeeds.
Verify the bundle against that base and inspect `refs/heads/rebuilt` in a separate checkout. Review every removal and listed serial without XML.
Replacing main requires separate approval and a preservation branch at the verified old HEAD. Candidate creation never pushes a branch.
Partial workflow probes cannot push and do not apply the global selection.
Import deduplication reads the current branch history. An archive branch does not suppress a missing revision in `main`.

After a full import, make sure that the files match the selection:

```bash
python -m admrules.validate ../admrule-kr --snapshot ../.cache/admrule/current_snapshot.json
```

The validator reports missing IDs, extra IDs, duplicate IDs, and incorrect revision serials.
New source types remain in the fetch results and produce warnings.
Add a new legitimate type to `VALID_ADMRULE_TYPES` before it passes the file validator.

If inline text is absent, the converter preserves original `첨부파일명` and `첨부파일링크` pairs.
It records these files as `원문첨부` and uses `본문출처: attachment-only`.
The Markdown body links to these documents. A `별표` alone does not replace the original body.
Both implementations accept original document attachments for `required_body_ids`.
