"""Checking agents that read through a language model (Claude, via the Anthropic SDK).

Used only when a credential is configured (see `voice()` below); otherwise the check runs with
ScriptedVoice and nothing leaves the machine.

What the model is given: the household's paragraph and the conditions on record (no address, no
identifier), the list of conditions of the agent's subject, and the agent's mandate from
rules.yaml. What it returns: for each condition, whether the words show it and which words, as
JSON checked against a schema and then by the check's own code (check.checked): a quote that is
not in the paragraph word for word is struck. What it cannot do: change a score or an amount.
Nobody can from here: the score is arithmetic on the registry's record, and a check only flags.
An answer that is refused, late or malformed makes that agent fall back to the scripted rules,
and the transcript records which voice read.

The paragraph is personal data. With this voice it is sent to the model's API; a real programme
would use a model it hosts or has a data agreement for. Here every household is invented.
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Mapping, Optional, Tuple

from app.needs import check
from app.needs.check import Case, Member, Objection, Sighting
from app.oracle.council_llm import DEFAULT_MODEL, FALLBACK_BETA

SYSTEM = """You check the registry of a disaster relief programme that pays aid on the XRP Ledger. \
Each household has a list of recorded conditions (from a fixed, published list) and a short \
paragraph describing its situation. The amount a household receives is computed from the \
recorded conditions by fixed rules. You do not set or change any score or amount. Your only job \
is to compare the paragraph with the conditions, so that a wrong record is noticed.

Rules:
- A condition is shown only if the paragraph states it about a member of this household. Do not \
infer it from age, origin or family shape, and do not count a statement about somebody else \
(a relative who lives elsewhere, a neighbour).
- For every condition you say is shown, quote the exact words that state it, copied verbatim \
from the paragraph (a phrase or a sentence, at least three words). A quote that is not in the \
paragraph is struck and the condition counts as not shown.
- Whether a condition is already on record must not change your reading.
- Notes are one plain sentence, under 200 characters."""


def _per_code(codes, item: dict) -> dict:
    return {"type": "object", "additionalProperties": False, "required": list(codes),
            "properties": {code: item for code in codes}}


class ModelVoice:
    def __init__(self, model: str = DEFAULT_MODEL, client: Optional[Any] = None, timeout: float = 60.0) -> None:
        self.name = self.model = model
        if client is None:
            import anthropic  # imported here so the project runs without the package or a key

            client = anthropic.Anthropic(timeout=timeout, max_retries=1)
        self.client = client

    def _ask(self, prompt: str, schema: dict) -> Tuple[dict, str]:
        response = self.client.beta.messages.create(
            model=self.model,
            max_tokens=3000,
            system=SYSTEM,
            messages=[{"role": "user", "content": prompt}],
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
            betas=[FALLBACK_BETA],  # same settings as the hold council's agents, see council_llm.py
            fallbacks="default",
        )
        if response.stop_reason != "end_turn":  # refusal, or cut off: not an answer
            raise RuntimeError(f"the model stopped with {response.stop_reason}")
        return json.loads(next(b.text for b in response.content if b.type == "text")), response.model

    def read(self, member: Member, case: Case) -> Dict[str, Sighting]:
        wanted = case.of(member.role)
        listed = "\n".join(f"{code}: {label}" for code, label in wanted)
        item = {"type": "object", "additionalProperties": False, "required": ["shown", "quote", "note"],
                "properties": {"shown": {"type": "boolean"}, "quote": {"type": "string"},
                               "note": {"type": "string"}}}
        data, model = self._ask(
            f"<paragraph>\n{case.situation}\n</paragraph>\n\n<you>\nName: {member.name}\nSubject: {member.role}\n"
            f"Mandate: {member.mandate}\n</you>\n\n<conditions>\n{listed}\n</conditions>\n\n"
            "For each condition, by its code: does the paragraph show it for this household? If it does, give "
            "the exact words in `quote`. If it does not, set `shown` to false and leave `quote` empty.",
            _per_code([code for code, _ in wanted], item))
        return {code: Sighting(bool(s["shown"]), str(s["quote"]), str(s["note"]), model)
                for code, s in data.items() if code in dict(wanted)}

    def contest(self, member: Member, case: Case, sightings: Mapping[str, Sighting]) -> Dict[str, Objection]:
        said = "\n".join(f'{code} ({case.label(code)}): "{s.quote}"' for code, s in sightings.items())
        item = {"type": "object", "additionalProperties": False, "required": ["agrees", "note"],
                "properties": {"agrees": {"type": "boolean"}, "note": {"type": "string"}}}
        data, model = self._ask(
            f"<paragraph>\n{case.situation}\n</paragraph>\n\n<you>\nName: {member.name}\nMandate: {member.mandate}\n"
            f"</you>\n\n<said_to_be_shown>\n{said}\n</said_to_be_shown>\n\n"
            "For each condition, by its code: do the quoted words really state that condition about this "
            "household? Set `agrees` to false when it is read into the words, when the words are about "
            "somebody else, or when the same paragraph says the opposite, and say why.",
            _per_code(list(sightings), item))
        return {code: Objection(bool(o["agrees"]), str(o["note"]), model)
                for code, o in data.items() if code in sightings}


def voice() -> check.Voice:
    """The voice the check uses here. NEEDS_VOICE: 'scripted', 'model', or 'auto' (the default:
    the model when an Anthropic credential is in the environment, scripted otherwise)."""
    choice = os.environ.get("NEEDS_VOICE", "auto").lower()
    has_key = bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))
    if choice == "scripted" or (choice == "auto" and not has_key):
        return check.ScriptedVoice()
    try:
        return ModelVoice(os.environ.get("NEEDS_MODEL") or os.environ.get("COUNCIL_MODEL") or DEFAULT_MODEL)
    except Exception:  # package missing or no usable credential: the check still takes place
        return check.ScriptedVoice()
