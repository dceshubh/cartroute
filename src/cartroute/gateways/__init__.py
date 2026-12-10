"""Deployment-mode platform pieces (ADR-027): the MCP tool server, the MCP gateway, the LLM gateway, and the
app-side clients that route through them when `CARTROUTE_DEPLOY_MODE=aws`.

In local mode none of this runs: the app calls OpenAI, Kroger, OpenStreetMap and Nominatim directly.
"""
