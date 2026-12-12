# YTDock invariants and regression coverage

The review starts at revision `115c022` (45 reachable commits). The arguments below
apply to the stated input domains. The generated tests in `tests/test_properties.py`
exercise the Python implementation. These are hand proofs and bounded checks.
They do not establish correctness of the full application or of FFmpeg, yt-dlp,
macOS, package signing, or the release workflow.

## Counterexamples found

| Prior assumption | Witness | Current behavior |
| --- | --- | --- |
| Rounding always leaves time for the final word | Split `aaaa b` at width 4 over [0,2) ms. The first boundary rounds to 2 and the second chunk disappears. The outer preparation check then rejects the cue. | Reserve 1 ms per remaining chunk. Both words fit. |
| Every decodable task marker has a mapping interface | Put `[]` in owner.json in a candidate task directory. The old code called `.get` on a list. | Report the directory as a residual without removing it. |
| Every unsafe lease raises an OS error | A second hard link to a lease raises UserError and used to abort recovery. | Preserve the directory and continue recovery. |
| An absent port and explicit zero are interchangeable | A playlist reference to `https://example.test:0/b` used to compare equal to the default HTTPS origin. | Reject port zero, matching the initial request parser. |
| Aspect repair always retains the longest side | A 640×360 input and ratio 1001:1000 yield 2002×2000. Even the smallest even exact pair exceeds the input. | Existing behavior retained. The enforceable constraints are even dimensions, exact ratio and the 8192 cap. |

## Proofs for local contracts

**Segmentation.** Let a nonempty cue occupy integer milliseconds [S,E), split
into n positive-length chunks. If E−S < n, adding n positive integer durations
would exceed the interval, so rejection is necessary. Otherwise set b₀ = S.
For 1 ≤ i ≤ n, project the rounded proportional boundary onto
[bᵢ₋₁+1, E−(n−i)]. By induction bᵢ₋₁ ≤ E−(n−i+1), initially by E−S ≥ n.
Thus the interval is nonempty and its upper bound gives the next induction
step. The last proportional boundary is E because the cumulative weight
equals the total. Hence bₙ = E. Each chunk receives exactly one consecutive,
positive interval. For positive width, splitting each word into successive
disjoint width-sized pieces and concatenating adjacent pieces with spaces
preserves every non-whitespace character in order.

**Filename.** Let T be the sanitized nonempty title. Each Unicode scalar
occupies at least one UTF-8 byte, so a prefix of at most 180 bytes has at most
180 scalars. Encoding the first 180 scalars therefore suffices. Slicing valid
UTF-8 at byte 180 can truncate only the last scalar. Ignoring that incomplete
suffix yields the longest valid prefix. The ID suffix is outside this budget.
This bounds the encoding work after the linear sanitization pass.

**Render margins.** For a nonempty set B of pixels brighter than 100 on a
w×h grayscale frame, B lies in [2,w−3] × [2,h−3] iff both coordinate extrema
on each axis lie in those ranges. Equivalently no element belongs to either
outer row or column on either side. This justifies both the bounding-box and
raw-frame decisions given identical pixels. The batch path relies on FFmpeg
returning one box per frame. Missing boxes, errors and odd dimensions trigger
individual checks. The integration test rotates valid, clipped and missing-glyph
cues through each position. It cannot prove identical rendering for all fonts.

**Frame differences.** Partition two equal-length buffers into consecutive
256-byte blocks, with a possibly shorter final block. An equal block contains
no index whose absolute difference exceeds 40. Each unequal block is scanned
in ascending order with the original predicate. Concatenation in block order
therefore yields exactly the scalar mask, including its order.

**Aspect.** For a reduced positive ratio p/q, any exact integer output is
(kp,kq). At least one of p,q is odd, so both dimensions are even iff k is
even. With M = max(p,q) and input longest side L, the implementation chooses
k = 2 max(1, floor(L/(2M))). For L ≥ 2M this is the largest even multiplier
that fits. Otherwise it chooses the minimum feasible pair. The final cap
check rejects either case above 8192.

## History and evidence

| Revision | Property coverage |
| --- | --- |
| 601b479 | Pairs of shell-sensitive filename characters, three spellings, fixed filter basenames |
| 24a5ebc | FFmpeg flag words of lengths 1 through 5 over .TSC and three whitespace variants |
| fa7214b | All four combinations of user and system Noto availability |
| 6eb93ff, 0b78495 | Single highlighted tab in both locales for every mode and width 35–150 |
| 5fb5682 | Every promotion of four waiting jobs, all 24 initial permutations |
| e5cc17f | Header permutations, transport headers, origin scope, redaction of all HTTP 4xx and 5xx statuses |
| c9a98c4 | Rotated URLs, representation changes and valid fragment index bounds |
| 743bb78 | Linked library versions around 63.16 and three explicit ports |
| 115c022 | All 81 asset multiplicity patterns with zero, one or two copies of each archive and checksum |

The asset check covers release selection only. Upgrade handoff, rollback,
certificate loading, process cancellation, network retries and actual terminal
focus still depend on the existing example and integration tests. CI runner
and font installation changes require release-environment validation.
The commit subjects and tests cannot establish a complete historical bug list.

## Measurement

Run `.venv/bin/python scripts/benchmark.py` with FFmpeg and ffprobe on PATH.
For comparison, run the same script against the baseline source with
`PYTHONPATH` pointing to its src directory. Local medians with Python 3.14.6 and
FFmpeg 7.1.1 follow. Times vary with system load.

| Workload | Baseline | Updated | Trials per revision |
| --- | ---: | ---: | ---: |
| Local subtitle preflight, 120 distinct cues at 1920×1080 | 14.411 s | 0.551 s | 3 |
| Filename, 50,000 copies of 界 | 1.383 s | 0.00546 s | 5 |
| Filename, 100 copies of 界 | 0.000022 s | 0.000013 s | 5 |

The long title is a stress case. These measurements exclude downloads and
video encoding. The batch fast path needs the bbox and metadata filters.
