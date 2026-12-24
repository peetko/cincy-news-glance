# One file per fix

Each `.json` file here holds the tests for one fix, so two open pull requests never edit the same
lines and never conflict. `scripts/check.py` reads `tests/cases.json` first, then every file here in
name order, and adds each file's cases to the end of the matching list.

Name a file after its date and what it fixes, e.g. `2026-12-22-i75-car-fire.json`. It uses the same
list names and case format as `tests/cases.json`, and only the lists it needs:

```json
{
 "_readme": "Dec 22, 2026: one I-75 car fire showed as two entries.",
 "grouping": [
  { "note": "…", "items": [ … ], "groups": [[0, 1]] }
 ]
}
```

Allowed lists: `headlines`, `same_story`, `grouping`, `misdated`, `own_copies`, `titles`, `feed_titles`.
Keys starting with `_` are notes. Any other name stops the check with an error, so a typo can't
quietly switch tests off.

Wrong-call reports from the screen (`pending`) and rules sent from the review page still go into
`tests/cases.json`; the workflows write them there.
