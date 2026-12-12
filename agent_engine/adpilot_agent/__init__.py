"""AdPilot for Gemini Enterprise: an ADK coordinator with an analyst (read-only tools) and an operator (gated
write tools), deployed to Vertex AI Agent Engine. It uses the same tool core and approval gate as the voice app;
the user's typed message is the approval. ADK discovers `root_agent` in agent.py.
"""
from . import agent  # noqa: F401  (ADK discovers `root_agent` in agent.py)
