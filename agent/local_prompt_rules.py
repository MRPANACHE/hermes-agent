"""Prompt rules of this line, kept out of ``prompt_builder``: its two Kanban additions and the removal of
Codex/Claude-only delegation policy from context files."""

import logging

logger = logging.getLogger(__name__)

KANBAN_STATUS_LINE_RULE = (
    "Notes/summaries start `Status: <Dutch, max 100 chars>`; block reasons "
    "`Blokkade: <specific Dutch reason, max 100 chars>`. Record at start/change/end; proof in metadata.\n"
)

KANBAN_BLOCKER_ROUTING = (
    "4. **Route the actual blocker.** Use `kanban_block(kind=\"needs_input\", reason=...)` for a decision or input "
    "you cannot infer, `kind=\"capability\"` for missing credentials/access, and `kind=\"dependency\"` only for "
    "an unfinished parent task. For a timed external dependency use `kanban_schedule(wake_at=<future ISO timestamp "
    "with timezone>, reason=...)`; the dispatcher resumes this same card when due. Do not invent a wake time. "
    "Keep input/capability blockers blocked until the owning human or agent supplies the missing prerequisite.\n"
)

CODEX_LUNA_SECTION_BEGIN = "<!-- BEGIN CODEX LUNA SUBSCRIPTION DELEGATION -->"
CODEX_LUNA_SECTION_END = "<!-- END CODEX LUNA SUBSCRIPTION DELEGATION -->"


def _strip_codex_only_delegation_sections(content: str, filename: str) -> str:
    """Remove Codex/Claude-only delegation policy from Hermes context.

    Shared ``AGENTS.md`` and ``CLAUDE.md`` files are also consumed directly by
    Codex and Claude, so their subscription-delegation policy must remain on
    disk. Hermes has native ``delegate_task`` children and must never receive
    that foreign runtime policy in its effective prompt. An unclosed marker is
    removed through EOF so a malformed edit fails closed instead of leaking
    the conflicting rule back into Hermes.
    """
    while CODEX_LUNA_SECTION_BEGIN in content:
        start = content.index(CODEX_LUNA_SECTION_BEGIN)
        end = content.find(CODEX_LUNA_SECTION_END, start)
        if end < 0:
            logger.warning(
                "Unclosed Codex-only delegation section in %s; stripping through EOF",
                filename,
            )
            content = content[:start]
            break
        end += len(CODEX_LUNA_SECTION_END)
        before = content[:start].rstrip()
        after = content[end:].lstrip()
        content = "\n\n".join(part for part in (before, after) if part)
    return content.strip()


def without_codex_sections(candidates):
    """Context-file ``(label, path, content)`` candidates with that policy removed; refused ones (``None``) drop out."""
    for label, path, content in candidates:
        if content is not None:
            yield label, path, _strip_codex_only_delegation_sections(content, label)
