"""Default installed v4 pure-SDK plugins."""

DEFAULT_PLUGINS = (
    # M2 Resource plugins
    "plugins.auth.plugin",
    "plugins.openai.plugin",
    "plugins.openai_compatible.plugin",
    "plugins.gemini.plugin",
    "plugins.mcp.plugin",
    "plugins.retrieval.plugin",
    "plugins.ssh.plugin",
    "plugins.openshift.plugin",
    # M3 Operation & Bridge plugins
    "plugins.web.plugin",
    "plugins.git.plugin",
    "plugins.github_actions.plugin",
    "plugins.codex.plugin",
    "plugins.claude.plugin",
    "plugins.a2a.plugin",
    "plugins.agents.plugin",
    "plugins.artifacts.plugin",
    "plugins.human_review.plugin",
    "plugins.verification.plugin",
    # M4 Domain Coordinator plugins
    "plugins.adlc.plugin",
    "plugins.adlc_git.plugin",
)
