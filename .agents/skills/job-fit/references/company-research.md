# Company research

Answer only the questions that change the decision. Load `WebSearch` and `WebFetch` via `ToolSearch`. Run searches in parallel.

## Six questions

1. **Who employs you?** Marketplaces, agencies and staffing firms write ads that read like the client's. Who signs, who you report to, whose product: say if they differ.
2. **What do they sell, and to whom?** One sentence.
3. **Size, stage, money.** Headcount, last funding round with its date, or profitable, or public. Always give the date with the amount.
4. **Are they in trouble?** Search "<company> layoffs" and "<company> <current year>". Nothing found is normal for small companies. Say so.
5. **What do staff say?** Glassdoor, Blind, Reddit, Levels.fyi. Report specific repeated points and the number of data points, not the star rating.
6. **What does it pay?** The ad, Levels.fyi, Glassdoor. Convert hourly to monthly at the stated hours. If nothing is published, write "not stated".

## Red flags (report, do not auto-reject)

- The employer is an intermediary.
- Unpaid take-home over about 2 hours.
- A wish list with no core.
- Level mismatch inside the ad: "Lead" with 3 years, "Senior" with 12.
- No named team, manager or product.
- The country list excludes where the user lives (see `data/context.md`).
- Time zone overlap the user cannot do. Do the arithmetic in the user's local time.

## Sourcing

Every claim carries its link in the same line. If something could not be found, say so. An empty search is evidence about the query. Widen it once before concluding.
