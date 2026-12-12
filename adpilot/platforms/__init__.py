"""The ad platform layer: everything that talks to Meta.

`base` defines the AdPlatform protocol and the normalised AdObject / PlatformError types; `meta` is the Marketing API
client (the one implementation); `_http` holds its retry policy and token redaction; `snapshot` wraps a client so
single ad set reads share one account-wide list call; `factory` builds the configured client for the app.
"""
