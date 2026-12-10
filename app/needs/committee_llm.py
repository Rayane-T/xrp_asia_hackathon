"""Committee agents that argue through a language model (Claude, via the Anthropic SDK).

Used only when a credential is configured (see `voice()` below); otherwise the committee speaks
with ScriptedVoice and nothing leaves the machine.

What the model is given: the case (the household's paragraph, its size, its zone code, the
baseline and the band; no name beyond what the paragraph itself says, no address, no identifier),
the agent's mandate from rules.yaml, and what the other agents said. What it returns: a figure,
quotes and an argument, as JSON checked against a schema and then by the committee's own code
(committee.checked_claim and the others): a quote that is not in the paragraph word for word is
struck, a figure outside the limits is brought back. What it cannot do: settle, add up, leave the
band, or write to the ledger. An answer that is refused, late or malformed makes that agent fall
back to the scripted rules, and the transcript records which voice spoke.

The paragraph is personal data. With this voice it is sent to the model's API; a real programme
would use a model it hosts or has a data agreement for. Here every household is invented.
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Mapping, Optional, Tuple

from app.needs import committee
from app.needs.committee import Answer, Case, Claim, Member, Objection, Verdict
from app.oracle.council_llm import DEFAULT_MODEL, FALLBACK_BETA

SYSTEM = """You sit on the need committee of a disaster relief programme that pays aid on the XRP \
Ledger. For each household the rules compute a baseline need score (0 to 100) from a few registry \
variables. The committee reads a short paragraph describing the household's situation and moves \
that score up or down within a fixed band. A higher score means more aid, so the discussion has to \
be one an auditor, a donor and the household itself could read and accept.

Rules of the discussion:
- Argue only from the paragraph. Every argument quotes the exact words it rests on, copied \
verbatim from the paragraph (a phrase or a sentence, at least three words). A quote that is not in \
the paragraph is struck, and a figure with no quote counts for nothing.
- Do not guess what the paragraph does not say, and do not infer hardship from age, origin or \
family shape alone. If nothing bears on your subject, say so and propose 0.
- Stay on your own subject. Another agent covers the others, and the same fact should not be \
counted twice.
- Figures are points on the need score. Positive means more need than the baseline assumes, \
negative means less. Use the size of the figure honestly: the limit is for the hardest cases.
- The baseline already counts household size and earlier disasters. Do not count them again.

You hold no key and nothing you say moves money: plain code checks your quotes, settles \
disagreements and keeps the score in the band. Write arguments of one to three plain sentences, \
under 500 characters, without headings or lists."""

_QUOTES = {"type": "array", "items": {"type": "string"}}
_CLAIM = {"type": "object", "additionalProperties": False, "required": ["delta", "quotes", "argument"],
          "properties": {"delta": {"type": "number"}, "quotes": _QUOTES, "argument": {"type": "string"}}}
_ANSWER = {"type": "object", "additionalProperties": False, "required": ["final", "quotes", "argument"],
           "properties": {"final": {"type": "number"}, "quotes": _QUOTES, "argument": {"type": "string"}}}


def _per_name(names, item: dict) -> dict:
    return {"type": "object", "additionalProperties": False, "required": list(names),
            "properties": {name: item for name in names}}


def _who(member: Member) -> str:
    return f"<you>\nName: {member.name}\nSubject: {member.role}\nMandate: {member.mandate}\n</you>"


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
            max_tokens=2000,
            system=SYSTEM,
            messages=[{"role": "user", "content": prompt}],
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
            betas=[FALLBACK_BETA],  # same settings as the hold council's agents, see council_llm.py
            fallbacks="default",
        )
        if response.stop_reason != "end_turn":  # refusal, or cut off: not an answer
            raise RuntimeError(f"the model stopped with {response.stop_reason}")
        return json.loads(next(b.text for b in response.content if b.type == "text")), response.model

    def claim(self, member: Member, case: Case) -> Claim:
        data, model = self._ask(
            f"<case>\n{case.text()}\n</case>\n\n{_who(member)}\n\nPropose your adjustment for your subject: "
            f"`delta` between {-case.per_agent:g} and {case.per_agent:g}, the quotes it rests on, and your argument.",
            _CLAIM)
        return Claim(float(data["delta"]), tuple(map(str, data["quotes"])), str(data["argument"]), model)

    def challenge(self, member: Member, case: Case, claims: Mapping[str, Tuple[Member, Claim]]
                  ) -> Dict[str, Objection]:
        said = "\n".join(f"{name} ({target.role}): {claim.delta:+g}. Quotes: "
                         + " | ".join(f'"{q}"' for q in claim.quotes) + f". {claim.argument}"
                         for name, (target, claim) in claims.items())
        item = {"type": "object", "additionalProperties": False,
                "required": ["agrees", "counter", "quotes", "argument"],
                "properties": {"agrees": {"type": "boolean"}, "counter": {"type": "number"},
                               "quotes": _QUOTES, "argument": {"type": "string"}}}
        data, model = self._ask(
            f"<case>\n{case.text()}\n</case>\n\n{_who(member)}\n\n<adjustments_proposed>\n{said}\n"
            "</adjustments_proposed>\n\nFor each adjustment, by the agent's name: do the quoted words carry the "
            "figure? Look for what the agent left out of the same paragraph, for a fact counted twice, and for "
            "a figure larger than its words. If the figure stands, set `agrees` to true. Otherwise set it to "
            "false, give in `counter` the figure you would accept (between 0 and the agent's figure: you can "
            "only bring a figure closer to zero), quote the words you rest on, and say why.",
            _per_name(list(claims), item))
        return {name: Objection(bool(o["agrees"]), float(o["counter"]), tuple(map(str, o["quotes"])),
                                str(o["argument"]), model) for name, o in data.items() if name in claims}

    def answer(self, member: Member, case: Case, claim: Claim, objection: Objection) -> Answer:
        data, model = self._ask(
            f"<case>\n{case.text()}\n</case>\n\n{_who(member)}\n\nYou proposed {claim.delta:+g}: {claim.argument}\n"
            f"The contradictor proposes {objection.counter:+g} instead. Quotes: "
            + " | ".join(f'"{q}"' for q in objection.quotes) + f". {objection.argument}\n\n"
            f"Answer it. Give your last figure in `final`, between {objection.counter:+g} and {claim.delta:+g}: "
            "come down as far as the objection is right, and hold where the paragraph supports you. Quote the "
            "words you still rest on.", _ANSWER)
        return Answer(float(data["final"]), tuple(map(str, data["quotes"])), str(data["argument"]), model)

    def verdicts(self, member: Member, case: Case,
                 exchanges: Mapping[str, Tuple[Member, Claim, Objection, Answer]]) -> Dict[str, Verdict]:
        said = "\n".join(f"{name} ({target.role}): first {claim.delta:+g}, you proposed {objection.counter:+g}, "
                         f"now {answer.final:+g}. {answer.argument}"
                         for name, (target, claim, objection, answer) in exchanges.items())
        item = {"type": "object", "additionalProperties": False, "required": ["accepts", "argument"],
                "properties": {"accepts": {"type": "boolean"}, "argument": {"type": "string"}}}
        data, model = self._ask(
            f"<case>\n{case.text()}\n</case>\n\n{_who(member)}\n\n<answers>\n{said}\n</answers>\n\n"
            "For each answer, by the agent's name: do you accept its last figure? If you do not, the "
            "facilitator takes the middle of that figure and yours. One sentence each.",
            _per_name(list(exchanges), item))
        return {name: Verdict(bool(v["accepts"]), str(v["argument"]), model)
                for name, v in data.items() if name in exchanges}


def voice(settle_within: float = 2.0) -> committee.Voice:
    """The voice the committee uses here. NEEDS_VOICE: 'scripted', 'model', or 'auto' (the default:
    the model when an Anthropic credential is in the environment, scripted otherwise)."""
    choice = os.environ.get("NEEDS_VOICE", "auto").lower()
    has_key = bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))
    if choice == "scripted" or (choice == "auto" and not has_key):
        return committee.ScriptedVoice(settle_within)
    try:
        return ModelVoice(os.environ.get("NEEDS_MODEL") or os.environ.get("COUNCIL_MODEL") or DEFAULT_MODEL)
    except Exception:  # package missing or no usable credential: the discussion still takes place
        return committee.ScriptedVoice(settle_within)
