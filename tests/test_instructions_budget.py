"""vault-4q3.1: what a host reads when it connects must fit what hosts actually read.

Claude Code keeps the first 4,096 characters of a server's ``instructions`` (2,048 before v2.1.296) and OpenAI asks for the first 512
to stand on their own (docs/mcp-app-spike.md in the planning repo, section 6). The rule that protects the person's data and the rule
that keeps rules answers grounded therefore come first, and the whole text, with the note a compact client gets, fits the limit.
The full grounding text (``GROUNDING``) stays the text the prompts, the skills and the council brief carry; it is not shortened.
"""
from vault.api import mcp, mcp_profile
from vault.api.mcp_catalog import GROUNDING, PROMPTS

CLAUDE_CODE_LIMIT = 4096
CHATGPT_ADVICE = 512


def flat(text):
    return " ".join(text.split())


def test_the_instructions_with_the_compact_note_fit_what_claude_code_reads():
    assert len(mcp.INSTRUCTIONS) + len(mcp_profile.INSTRUCTIONS_NOTE) <= CLAUDE_CODE_LIMIT


def test_the_first_512_characters_hold_the_preview_rule_and_the_verified_quote_rule():
    head = flat(mcp.INSTRUCTIONS)[:CHATGPT_ADVICE]
    assert "run the change only once the person has said yes to that preview" in head
    assert "Never answer a rules or card question from memory" in head
    assert "verify_citation" in head


def test_the_rules_that_protect_the_person_are_inside_the_first_4096_characters():
    head = flat(mcp.INSTRUCTIONS)[:CLAUDE_CODE_LIMIT]
    for rule in ("Never present source material as the Vault's own", "not endorsed by Wizards of the Coast",
                 "never present them as the person's own",           # tags and notes an assistant writes
                 "send the confirmation only when they clearly asked for that exact reset",
                 "send confirm true only once the person said yes",  # sign_out
                 "Never say which shop is cheapest", "never call a price \"current\"",
                 "Report each number exactly as a tool returned it", "has no power score",
                 "present them only if valid is true", "council_brief", "Ask before saving a deck from a link",
                 "repeat the answer's `attribution`"):
        assert rule in head, rule


def test_the_full_grounding_text_still_travels_with_every_prompt():
    assert all(GROUNDING in p["text"] for p in PROMPTS)


def test_the_short_instructions_are_a_deliberate_subset_not_the_grounding_text():
    assert GROUNDING not in mcp.INSTRUCTIONS and len(GROUNDING) > len(mcp.INSTRUCTIONS)
