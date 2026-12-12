"""A local stand-in for the Meta Marketing API (Graph v27), for development and tests without a sandbox account.

`meta_graph` serves the Graph endpoints AdPilot uses, with Meta's error envelope and paging; `common` holds the
shared FastAPI plumbing and failure injection. The app reaches it only through META_GRAPH_BASE in .env.
"""
