# AI Assistance Log

Record of AI tools used while building this project: what was asked, what was produced, and what was changed by hand.

| Date | Tool | Task | Outcome / manual changes |
|---|---|---|---|
| 2026-11-23 | Claude Code | Project scaffolding: folder structure, CLAUDE.md, Streamlit shell, phase state machine | Renamed `agents/` to `se_agents/` to avoid shadowing the `openai-agents` SDK module `agents`. |
| 2026-11-23 | Claude Code | Switched LLM provider from OpenAI to OpenRouter (`deepseek/deepseek-v4.1-flash-1017`) | **Why:** the course disabled OpenAI keys; OpenRouter keys come with a daily budget per group. **Changes:** new `core/llm.py` with the SDK pointed at OpenRouter, chat_completions API, tracing off. Prompt-based JSON plus pydantic validation with one repair retry (DeepSeek may not support strict `json_schema`). Backoff retries replace the fallback-model plan. Clear UI message on 402/429. Optional response cache (`LLM_CACHE`). `scripts/check_llm.py` smoke test. **Found during verification:** the SDK rejects the `deepseek/` model string as an unknown provider prefix, so agents get an explicit `OpenAIChatCompletionsModel`. |
