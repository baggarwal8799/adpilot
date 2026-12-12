"""AdPilot: a voice-first media-buying agent for Meta ads, built on Gemini.

`tools` is the single tool core (read the numbers, diagnose, propose and run changes) shared by the voice app
(`server` + `voice`) and the Gemini Enterprise agent (`agent_engine/`). `analytics` computes every number the agent
speaks; `gate` is the only path to a write on Meta and accepts it only after the user's explicit approval
(`approval` classifies the reply); `audit` records every step. `data` and `platforms` are the data and Meta layers.
"""
