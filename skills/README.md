# Bursar agent skill

The portable [`bursar` skill](bursar/SKILL.md) helps coding agents integrate and review metering, credit operations, leases, and provider billing across the Python, TypeScript, and Go SDKs. It points agents to the installed release and its exact APIs before making changes.

## Install and use

The Skills CLI requires Node.js 22.20 or later. Install at project scope so the skill can be reviewed alongside the application.

```bash
npx skills add zonastery/bursar@bursar
```

For a workstation-wide installation, add `--global`. Update the project-scoped Bursar skill with `npx skills update bursar --project`. See the [Skills CLI](https://github.com/vercel-labs/skills) for supported agents and options.

In Codex, invoke the skill explicitly with a task such as `Use $bursar to reconcile a timed-out settlement without rerunning the job.` Other agents may use different invocation syntax. The [agent skill guide](https://zonastery.github.io/bursar/docs/agent-skills) includes recovery and provider migration examples.

## Maintain

Keep `bursar/SKILL.md` concise and aligned with supported releases. Preserve `bursar/agents/openai.yaml` metadata and validate `bursar/assets/pricing.config.example.yaml` with `bursar config validate` when changing the example. Check the skill against the [Agent Skills specification](https://agentskills.io/specification), installed SDK signatures, and current financial safety guidance when changing behavior.
