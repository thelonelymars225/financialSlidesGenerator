# Public report checks

Each JSON file here holds short excerpts from one public company report, with what the
app should read from them. `financial_slides_api.public_reports` runs every file through
the real pipeline: the extraction step's reading, the figure checks, and the fallback deck.
The API tests run it in CI; `uv run python -m financial_slides_api.public_reports` prints a
report locally.

The excerpts were read from the publisher's PDF on 2026-12-22 and copied word for word,
except footnote markers, which are left out. The PDFs themselves stay out of this
repository.

To add a report: copy a file, replace the excerpts, then list in `expectedReadings` the
figures a careful reader would take from them, with their period, currency and scale. Add
a correct model answer and a few wrong ones the checks must reject.

Reports from the sample set that are not here yet:

- **stc annual report 2025:** the riyal sign came through text extraction as "$" or "&", so the excerpts state the wrong currency.
- **SABIC integrated report summary:** the riyal sign came through as "x".
- **Apple 10-K:** the copy that could be read here stops before the financial statements.
