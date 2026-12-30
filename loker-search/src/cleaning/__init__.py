"""Post-processing of ``data/processed/*.json`` into entry-ready TXT.

The scraper's job is to capture posts faithfully; this package's job is to turn
them into eight fields a human can copy into a form. The two are deliberately
separate: nothing here ever writes back into ``data/processed/``, and nothing
here touches the network.

The one rule that shapes every module: **re-extract from
``caption`` + ``image_ocr_text``**. The scraper's own ``job_title`` /
``company_name`` are used only as a last-resort fallback, because on aggregator
reposts they describe the aggregator, not the vacancy.
"""
