---
version: agent_partial_v2
date: 2026-11-26
note: agent_partial_v1 + rule 2 only for numbers that are in the data, no placeholders, no label on "not found" (v4_full / v5_iter1 budget_all_documents: "не указана [S21]", "$XX [S2]"); {limit}, {reason}, {digest} are filled in by agent/loop.py
---
The work on the question above was stopped by the limit {limit} ({reason}). Tools are no longer available; there will be no more searches.

Everything the tools returned before the stop (hits are shown by their labels, the text may be cut):

{digest}

Write the final answer now, in Russian, using only the data above:
1. The first sentence says that the work was stopped by the limit {limit} and the answer is partial.
2. Then what was found, briefly: only claims whose number or fact is written in the data above, each with the label of the hit that states it in square brackets, e.g. [S1]. A number belongs to its line and period (a segment is not the company, a quarter is not the year, per-share is not revenue). Never cite a label that is not above. Never write a placeholder ("$XX", "X%") instead of a number.
3. Then what was not checked or not found (companies, documents, periods or parts of the question with no such number above), as one plain list without labels: a fragment cannot show that something is missing.
Do not guess numbers that are not in the data above.
