"""Default installed features; optional SDK imports are resolved at registration."""

DEFAULT_PLUGINS = (
    "plugins.retrieval.plugin",
    "plugins.a2a.plugin",
    "plugins.adlc.plugin",
    "plugins.adlc_git.plugin",
    "plugins.agents.plugin",
    "plugins.artifacts.plugin",
    "plugins.claude.plugin",
    "plugins.codex.plugin",
    "plugins.deep_agent.plugin",
    "plugins.gemini.plugin",
    "plugins.git.plugin",
    "plugins.human_interaction.plugin",
    "plugins.human_review.plugin",
    "plugins.mas.plugin",
    "plugins.mcp.plugin",
    "plugins.openai.plugin",
    "plugins.openai_compatible.plugin",
    "plugins.openshift.plugin",
    "plugins.routing.plugin",
    "plugins.ssh.plugin",
    "plugins.testing.plugin",
    "plugins.verification.plugin",
    "plugins.web.plugin",
)

DEFAULT_V4_PLUGINS = (
    "plugins.auth.v4",
    "plugins.openai.v4",
    "plugins.openai_compatible.v4",
    "plugins.gemini.v4",
    "plugins.mcp.v4",
    "plugins.retrieval.v4",
    "plugins.ssh.v4",
    "plugins.openshift.v4",
)
