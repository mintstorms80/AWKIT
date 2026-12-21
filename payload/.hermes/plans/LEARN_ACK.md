<!-- WRITER: ARCHITECT | APPEND-ONLY: a later row for the same key supersedes; rows are never edited -->
# LEARN_ACK
Rule: the Architect appends one row per judged suggestion (Key = its kind, plus its first id token such as CHK-008 when it has one; Hits = the count it showed; Reason not empty); learn.py hides it until its count reaches Hits + 3; an upgrade creates this file when it is missing and never overwrites it.
| Key | Hits | Date | Reason |
|---|---|---|---|
