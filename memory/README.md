# Memory of the submitted sales week

What the agents held, as it stood at the end of week 1 (`week-1/`, day 8) and at the week's end (`end-day-10/`):
one file per scope (`prospect`, `work`, `business`), each entry with its source, time and author, and its lineage
(`replaced_by`); the commitments, the thread summaries, and the suppression list (salted hashes only, never an
address). A person who asked to be forgotten keeps only the hash; their entries carry `forgotten_at` and no value.
CONTEXT.md describes the scopes and who reads and writes each.

**No real personal data.** Every person and company here is invented for the simulated market (`market/companies/`,
each file headed "Invented"), and every address is on the reserved `.example` domain; `scripts/scan.py` found no
credential and no other address in these files before the commit.
