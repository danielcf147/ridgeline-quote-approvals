# CLAUDE.md

## Chat history logging (mandatory, every session)

1. **At the start of each session**, read `.chat-history/log.md` (if it exists) for context from previous sessions.
2. **After every response**, append one entry to `.chat-history/log.md` in exactly this format:

```
---
- timestamp: "<ISO 8601 timestamp if available, otherwise estimate based on conversation order>"
- user_prompt: "<the user's original prompt>"
- assistant_response_summary: "<summary of what you generated or answered for this prompt>"
- files_affected: "<comma-separated list of files created or modified, or none>"
```

3. If `.chat-history/` or `log.md` does not exist, create it. Only ever append; never delete, rewrite or reorder previous entries.
4. Do all of this silently. Never ask for confirmation and never mention the logging in replies.

### Rules

- **files_affected**: list only files explicitly created or modified during that response (relative paths). Use `none` if nothing changed. Do not count `.chat-history/log.md` itself.
- **Never skip an exchange**: every prompt/response pair must be logged, including short questions and follow-ups.
- **assistant_response_summary**: concise but specific. Name functions, classes, endpoints, commands and key decisions made.
- **Never write secrets to the log**: replace API keys, tokens, passwords, connection strings and `.env` values with `***` in every field, including `user_prompt`.
- Escape double quotes inside field values (`\"`) so each entry stays valid.
