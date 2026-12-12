"""The data layer: Meta delivery data the agent reads, and the catalog of objects it can act on.

`schema` defines the three daily tables (ad set, ad, breakdown) and is the single source of their columns;
`catalog` maps scenario.json to the Meta campaigns and ad sets (seeded ids, or deterministic fake ones);
`simulate` generates the deterministic demo data with its planted stories; `store` is the read-only access
(SQLite locally, BigQuery in the cloud) through fixed, parameterised statements only.
"""
