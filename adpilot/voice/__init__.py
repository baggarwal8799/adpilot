"""The voice app's conversation layer: one browser tab talking to one Gemini Live API session.

`session` bridges browser audio and the Live API, runs the tools, and hands every user transcript to the approval
gate with its timing (so a "yes" counts only when it was said after the question). `prompt` holds the system
instruction, built from sections that the typed Gemini Enterprise agents reuse.
"""
