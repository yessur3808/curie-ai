import re
from typing import Dict, List, Optional
from agent.conversation_contract import ACKNOWLEDGEMENT, repetition_feedback


class PersonalityAdapter:
    """Infers conversation context and returns personality modulation hints."""

    _DISTRESS_PATTERNS = re.compile(
        r"\b(help|scared|afraid|anxious|panic|overwhelmed|stressed|hurt|sad|depressed|crisis)\b",
        re.IGNORECASE,
    )
    _FRUSTRATION_PATTERNS = re.compile(
        r"\b(?:ugh+|annoying|annoyed|frustrat(?:ed|ing)|wiped me out|exhausted|"
        r"drives me crazy|fed up|sick of|hate when|what a day|can['’]t catch a break)\b",
        re.IGNORECASE,
    )
    _BANTER_PATTERNS = re.compile(
        r"\b(?:lol|lmao|haha+|hehe+|rofl|send help|roast (?:this|that|my)|"
        r"be sarcastic|give me (?:some )?sarcasm|tease me|hot take|"
        r"terrible idea or visionary)\b",
        re.IGNORECASE,
    )
    _TECHNICAL_PATTERNS = re.compile(
        r"\b(code|python|bug|error|stack|api|database|algorithm|optimi[sz]e|debug|architecture|model)\b",
        re.IGNORECASE,
    )
    _FORMAL_PATTERNS = re.compile(
        r"\b(?:formal|professional tone|business tone|official wording|executive summary|"
        r"cover letter|legal memo|formal report)\b",
        re.IGNORECASE,
    )
    _CELEBRATION_PATTERNS = re.compile(
        r"\b(yes|yay|great|awesome|amazing|won|success|passed|done|finally)\b",
        re.IGNORECASE,
    )
    _URGENT_PATTERNS = re.compile(
        r"\b(urgent|asap|immediately|now|quick|emergency|right away)\b",
        re.IGNORECASE,
    )
    _SOCIAL_PATTERNS = re.compile(
        r"^(?:(?:hi+|hello+|hey+|bonjour|good\s+(?:morning|afternoon|evening))"
        r"(?:\s+curie)?[,!. ]*)?(?:how\s+are\s+you(?:\s+doing)?|how(?:'s|\s+is)\s+it\s+going)"
        r"[?!. ]*$|^(?:hi+|hello+|hey+|bonjour)(?:\s+curie)?[?!. ]*$",
        re.IGNORECASE,
    )
    _SOCIAL_ACKNOWLEDGEMENT_PATTERNS = ACKNOWLEDGEMENT
    _CORRECTION_PATTERNS = re.compile(
        r"^(?:no[,!. ]+)?(?:there (?:is|are) (?:no|none)\b|there(?:'s| is) none\b|"
        r"that(?:['’]s| is| was) not\b|i (?:do not|don['’]t) (?:have|need|want)\b|"
        r"i(?:['’]m| am) not\b|i(?:['’]m| am) working\b.{0,120}\b"
        r"(?:do not|don['’]t) need\b)",
        re.IGNORECASE,
    )
    _DEEP_PATTERNS = re.compile(
        r"\b(?:in depth|deep dive|detailed|thorough|comprehensive|step[- ]by[- ]step|"
        r"explain fully|full analysis|all the details|from first principles)\b",
        re.IGNORECASE,
    )
    _SUBSTANTIVE_PATTERNS = re.compile(
        r"\b(?:why|how|compare|analy[sz]e|research|plan|design|implement|debug|fix|"
        r"review|architecture|tradeoffs?|recommend|explain|projects?|ideas?|brainstorm|"
        r"build|create|draft|write|summari[sz]e|evaluate|investigate)\b",
        re.IGNORECASE,
    )
    _LIGHTWEIGHT_OPINION_PATTERNS = re.compile(
        r"\b(?:do you think|what do you think|pick one|which (?:one|would you)|"
        r"your opinion|give me (?:one|your) opinion|tell me why (?:that|this|it)|"
        r"be honest|terrible idea or visionary)\b",
        re.IGNORECASE,
    )
    _COMPLEX_DOMAIN_PATTERNS = re.compile(
        r"\b(?:code|api|database|algorithm|architecture|security|network|model|"
        r"medical|medicine|legal|contract|financial|investment|trading|physics|"
        r"engineering|statistics|research|diagnos(?:e|is)|risk analysis)\b",
        re.IGNORECASE,
    )
    _COMMAND_PATTERNS = re.compile(
        r"^(?:(?:please\s+)|(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?))?"
        r"(?:turn|switch|set|start|stop|open|close|lock|unlock|"
        r"enable|disable|run|send|show|check|cancel|pause|resume|remind|schedule)\b",
        re.IGNORECASE,
    )

    def infer_context(
        self,
        user_text: str,
        user_profile: Optional[Dict] = None,
        history: Optional[List] = None,
    ) -> Dict:
        text = (user_text or "").strip()

        user_emotion = "neutral"
        if self._DISTRESS_PATTERNS.search(text):
            # Playful cries like "coffee machine broke, send help lol" are banter,
            # not genuine crisis distress.
            if self._BANTER_PATTERNS.search(text) and not re.search(
                r"\b(?:scared|afraid|anxious|panic|overwhelmed|hurt|sad|depressed|crisis)\b",
                text,
                re.IGNORECASE,
            ):
                user_emotion = "banter"
            else:
                user_emotion = "distress"
        elif self._FRUSTRATION_PATTERNS.search(text):
            user_emotion = "frustration"
        elif self._BANTER_PATTERNS.search(text):
            user_emotion = "banter"
        elif self._CELEBRATION_PATTERNS.search(text):
            user_emotion = "celebratory"
        elif self._TECHNICAL_PATTERNS.search(text):
            user_emotion = "technical"

        urgency = bool(self._URGENT_PATTERNS.search(text))
        explicitly_formal = bool(self._FORMAL_PATTERNS.search(text))
        mode = (
            "urgent" if urgency else ("professional" if explicitly_formal else "casual")
        )

        if self._SOCIAL_PATTERNS.fullmatch(
            text
        ) or self._SOCIAL_ACKNOWLEDGEMENT_PATTERNS.fullmatch(text):
            interaction_kind = "social"
        elif self._CORRECTION_PATTERNS.search(text) or repetition_feedback(text):
            interaction_kind = "correction"
        elif self._COMMAND_PATTERNS.search(text):
            interaction_kind = "command"
        elif self._SUBSTANTIVE_PATTERNS.search(text):
            interaction_kind = "explanation"
        else:
            interaction_kind = "conversation"

        trust_signal = "new"
        history_len = len(history or [])
        if history_len >= 20:
            trust_signal = "high"
        elif history_len >= 6:
            trust_signal = "medium"

        if self._SOCIAL_PATTERNS.fullmatch(
            text
        ) or self._SOCIAL_ACKNOWLEDGEMENT_PATTERNS.fullmatch(text):
            response_depth = "social"
        elif self._DEEP_PATTERNS.search(text):
            response_depth = "deep"
        elif interaction_kind in {"command", "correction"}:
            response_depth = "brief"
        elif (
            self._SUBSTANTIVE_PATTERNS.search(text)
            and not (
                len(text.split()) <= 32
                and self._LIGHTWEIGHT_OPINION_PATTERNS.search(text)
                and not self._COMPLEX_DOMAIN_PATTERNS.search(text)
            )
        ) or len(text.split()) > 28:
            response_depth = "focused"
        else:
            response_depth = "brief"

        adaptation = (user_profile or {}).get("_adaptation", {})
        verbosity = adaptation.get("verbosity", "balanced")
        if response_depth not in {"social", "deep"} and not urgency:
            if verbosity == "concise":
                response_depth = "brief"
            elif verbosity == "detailed" and interaction_kind != "command":
                response_depth = "deep" if response_depth == "focused" else "focused"
        if adaptation.get("research_depth") == "deep" and re.search(
            r"\b(?:research|investigate|compare sources?)\b", text, re.I
        ):
            response_depth = "deep"

        return {
            "mode": mode,
            "user_emotion": user_emotion,
            "urgency": urgency,
            "history_len": history_len,
            "trust_signal": trust_signal,
            "response_depth": response_depth,
            "interaction_kind": interaction_kind,
            "explicitly_formal": explicitly_formal,
            "adaptation_tone": adaptation.get("tone"),
            "adaptation_humor": adaptation.get("humor"),
            "adaptation_sarcasm": adaptation.get("sarcasm"),
            "preferred_tools": list(adaptation.get("preferred_tools", [])),
            "user_profile_keys": sorted(list((user_profile or {}).keys())),
        }
