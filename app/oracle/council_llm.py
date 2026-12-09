"""A council agent that argues through a language model (Claude, via the Anthropic SDK).

Used only when a credential is configured (see `voice()` below); otherwise the council speaks
with ScriptedVoice and nothing leaves the machine.

What the model is given: the brief (scores and tiers per zone, no household, no person), the
party's mandate from rules.yaml, and what was said so far in the debate. What it returns: one
position, as JSON checked against a schema and then against the outcomes on the table
(council.checked). What it cannot do: count the positions, change the brief, or sign. A reply
that is refused, late or malformed makes that party fall back to its scripted mandate, and the
transcript records which voice spoke.
"""
from __future__ import annotations

import json
import os
from typing import Any, Optional, Sequence

from app.oracle import council
from app.oracle.agents import Message

DEFAULT_MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"

SYSTEM = """You speak for one party on the hold council of a disaster relief programme that pays \
aid on the XRP Ledger. Aid is paid automatically from sensor data. Later, ground reports can raise \
a zone to a higher tier and trigger a further payment. When the reports are far above the \
instruments, or would raise a zone several tiers at once, the rules pay nothing and hand the \
question to this council: the donors whose money would go out, the municipality, and the \
programme coordinator. The council chooses exactly one of the outcomes listed in the brief.

Argue your party's interest as its mandate describes it, honestly and from the figures in the \
brief. The other parties have different interests and that is expected: the point of the debate \
is that each side is heard before people sign. Engage with what the others actually said. If the \
facilitator has put a compromise to the council, say whether your party can live with it; moving \
is allowed when another party's argument is good, and holding your position is allowed when your \
mandate requires it.

Your words are a recommendation to the people of your party. They read them and then decide \
whether to sign. You hold no key and nothing you say moves money.

Reply with the position only: the outcome your party prefers, every outcome it could sign \
(including the preferred one), and an argument of two to four plain sentences (under 700 \
characters) addressed to the other parties, without headings or lists.

List an outcome as one your party could sign only if its people would really put their \
signature under it today. Do not add an outcome out of courtesy to the others: the facilitator \
counts those answers, and a signature you would not give misleads the council."""


def _schema(options: Sequence[str]) -> dict:
    return {"type": "object", "additionalProperties": False, "required": ["prefers", "accepts", "argument"],
            "properties": {"prefers": {"type": "string", "enum": list(options)},
                           "accepts": {"type": "array", "items": {"type": "string", "enum": list(options)}},
                           "argument": {"type": "string"}}}


def _heard(heard: Sequence[Message]) -> str:
    lines = []
    for m in heard:
        c = m.content
        if c.get("kind") == "brief":
            continue
        if c.get("kind") == "proposal":
            lines.append(f"Facilitator (round {c['round']}): {c['summary']}")
        else:
            lines.append(f"{m.sender} ({c.get('role', '')}, round {c['round']}): prefers {c['prefers']}, "
                         f"could sign {', '.join(c['accepts'])}. {c['argument']}")
    return "\n".join(lines) or "Nobody has spoken yet: you open."


class ModelVoice:
    def __init__(self, model: str = DEFAULT_MODEL, client: Optional[Any] = None, timeout: float = 60.0) -> None:
        self.name = self.model = model
        if client is None:
            import anthropic  # imported here so the project runs without the package or a key

            client = anthropic.Anthropic(timeout=timeout, max_retries=1)
        self.client = client

    def speak(self, party: council.Party, brief: council.Brief, heard: Sequence[Message],
              proposal: Optional[str] = None) -> council.Position:
        ask = (f"The facilitator asks every party whether it can accept \"{council.LABEL[proposal]}\" "
               f"({proposal}). Give your party's position now." if proposal
               else "Give your party's opening position.")
        prompt = (f"<brief>\n{brief.text()}\n</brief>\n\n"
                  f"<your_party>\nName: {party.name}\nRole: {party.role}\nMandate: {party.mandate}\n"
                  f"As a guide, this party normally accepts ground reports up to {party.accepts_gap:g} "
                  "points above the instruments without asking for a limit.\n</your_party>\n\n"
                  f"<debate_so_far>\n{_heard(heard)}\n</debate_so_far>\n\n{ask}")
        response = self.client.beta.messages.create(
            model=self.model,
            max_tokens=2000,
            system=SYSTEM,
            messages=[{"role": "user", "content": prompt}],
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": _schema(brief.options)}},
            # A safety classifier can decline a request; let the API retry it on the model
            # Anthropic recommends, so one false positive does not silence a party.
            betas=[FALLBACK_BETA],
            fallbacks="default",
        )
        if response.stop_reason != "end_turn":  # refusal, or cut off: not a position
            raise RuntimeError(f"the model stopped with {response.stop_reason}")
        data = json.loads(next(b.text for b in response.content if b.type == "text"))
        return council.Position(str(data["prefers"]), tuple(str(o) for o in data["accepts"]),
                                str(data["argument"]), response.model)


def voice() -> council.Voice:
    """The voice the council uses here. COUNCIL_VOICE: 'scripted', 'model', or 'auto' (the
    default: the model when an Anthropic credential is in the environment, scripted otherwise)."""
    choice = os.environ.get("COUNCIL_VOICE", "auto").lower()
    has_key = bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))
    if choice == "scripted" or (choice == "auto" and not has_key):
        return council.ScriptedVoice()
    try:
        return ModelVoice(os.environ.get("COUNCIL_MODEL") or DEFAULT_MODEL)
    except Exception:  # package missing or no usable credential: the debate still takes place
        return council.ScriptedVoice()
