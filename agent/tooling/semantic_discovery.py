"""Zero-keyword semantic tool discovery for intuitive read-only capability referral.

Bridges everyday, implicit user phrasing ("Should I wear a hoodie?", "Am I free
around 3pm tomorrow?", "Did Clara get back to me?", "What should I pack for my
trip?") to Curie's registered READ-ONLY capabilities without relying on rigid
domain keywords.

Design invariants:
1. Read-only only: never proposes or unlocks mutating capabilities.
2. Dual-layer scoring: automatically uses local dense embeddings (e.g.
   ``embed-gemma:300m`` via ``memory.embeddings``) when enabled, combined with
   an always-on, zero-latency (<1ms) concept + stemmed TF-IDF exemplar matcher
   so offline deployments and unit tests remain fast and deterministic.
3. Conservative negative gate: suppresses pure casual chat, emotional venting,
   writing/drafting, coding, conceptual explanations, and mutating commands so
   ordinary conversation never misfires tools.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
import threading
from typing import Iterable, Sequence

from memory.embeddings import (
    active_embedding_model,
    cosine_similarity,
    embed_text,
    embeddings_enabled,
)

# ── Negative / safety gates ────────────────────────────────────────────────

_MUTATING_INTENT = re.compile(
    r"\b(?:send|post|publish|tweet|reply to|create|schedule|book|delete|remove|"
    r"cancel|turn\s+(?:on|off)|switch\s+(?:on|off)|dim|brighten|"
    r"set\s+(?:the\s+)?(?:light|lamp|ac|thermostat|alarm|reminder|timer)|"
    r"buy|sell|trade|transfer|git\s+commit|commit\s+(?:this|these|the|my|changes|code)|"
    r"push|organize\s+files|modify|edit\s+file)\b",
    re.I,
)

_NON_TOOL_CONVERSATION = re.compile(
    r"^\s*(?:(?:hey|hi|yo|hello)[, ]+(?:curie[, ]+)?)?"
    r"(?:(?:please|(?:can|could|would|will)\s+you(?:\s+please)?)\s+)?"
    r"(?:draft|write|compose|rewrite|edit|tighten|shorten|rephrase|translate|"
    r"explain|define|describe|implement|code|refactor|debug)\b|"
    r"\b(?:difference\s+between|python\s+function|rust\s+or\s+go|just\s+venting|"
    r"i\s+love\s+(?:cozy|rainy|sunny|snowy|warm|cold)|"
    r"torn\s+between|what\s+do\s+you\s+think\s*\??$|"
    r"how(?:'s| is)\s+your\s+(?:day|night|evening|morning)\s+going)\b",
    re.I,
)

_VENTING_STATEMENT = re.compile(
    r"^\s*(?:my\s+(?:schedule|week|day|month|inbox)\s+(?:has\s+been|is|was)\s+"
    r"(?:crazy|wild|busy|insane|packed|rough|hectic)|"
    r"honestly\s+just\s+venting)\b",
    re.I,
)

_PHYSICS_OR_TRIVIA_WHY = re.compile(
    r"^\s*why\s+(?:does|do|is|are)\s+(?:warm\s+water|cold\s+water|the\s+sky|ice|"
    r"stars|floating\s+point|ssds?|heat|light|sound|water|air|gravity)\b",
    re.I,
)

_TOKEN_RE = re.compile(r"[a-z0-9']+")
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "for",
        "from",
        "get",
        "got",
        "had",
        "has",
        "have",
        "he",
        "her",
        "here",
        "him",
        "his",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "just",
        "me",
        "my",
        "of",
        "on",
        "or",
        "our",
        "she",
        "should",
        "so",
        "still",
        "that",
        "the",
        "their",
        "them",
        "there",
        "these",
        "they",
        "this",
        "to",
        "too",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
    }
)


def _stem(token: str) -> str:
    t = token.strip("'").casefold()
    for suffix in ("ing", "ed", "es", "s"):
        if len(t) > 4 and t.endswith(suffix):
            return t[: -len(suffix)]
    return t


def _tokenize(text: str) -> list[str]:
    return [
        _stem(tok)
        for tok in _TOKEN_RE.findall(str(text or "").casefold())
        if len(tok) >= 2 and tok not in _STOPWORDS
    ]


@dataclass(frozen=True, slots=True)
class SemanticToolMatch:
    tool_name: str
    domain: str
    intent_leaf: str
    score: float
    reason: str


@dataclass(frozen=True, slots=True)
class _CapabilityProfile:
    tool_name: str
    domain: str
    intent_leaf: str
    exemplars: tuple[str, ...]
    concept_patterns: tuple[re.Pattern[str], ...]


_CAPABILITY_PROFILES: tuple[_CapabilityProfile, ...] = (
    _CapabilityProfile(
        tool_name="weather",
        domain="weather",
        intent_leaf="weather",
        exemplars=(
            "should I wear a hoodie or t-shirt when I head out",
            "do I need a jacket or coat outside tonight",
            "is it shorts weather or chilly outside right now",
            "would tonight be nice for an outdoor run or too freezing",
            "should I dress warm for my trip",
            "what should I pack for my upcoming trip",
            "is it humid or muggy outside today",
        ),
        concept_patterns=(
            re.compile(
                r"\b(?:wear|bring|need|pack|dress)\b.{0,35}\b"
                r"(?:hoodie|jacket|coat|sweater|shorts|t-?shirt|layers?|warm|light)\b",
                re.I,
            ),
            re.compile(
                r"\b(?:shorts\s+weather|too\s+(?:cold|hot|freezing|chilly|humid|muggy)|"
                r"(?:chilly|freezing|hot|warm|humid|muggy)\s+outside|"
                r"outdoor\s+(?:run|walk|hike|picnic)|dress\s+warm)\b",
                re.I,
            ),
            re.compile(
                r"\bwhat\s+should\s+i\s+pack\s+for\s+(?:my\s+)?(?:upcoming\s+)?(?:trip|vacation|flight|travel)\b",
                re.I,
            ),
        ),
    ),
    _CapabilityProfile(
        tool_name="calendar_list",
        domain="calendar",
        intent_leaf="external_account_read",
        exemplars=(
            "am I free around 3pm tomorrow",
            "do I have anything going on tomorrow afternoon",
            "do I have an open slot for coffee around noon",
            "what does my afternoon look like today",
            "when is my next free window tomorrow",
            "am I double booked this week",
        ),
        concept_patterns=(
            re.compile(
                r"\b(?:am\s+i|are\s+we)\s+(?:free|busy|available|open|booked|double[- ]booked)\b",
                re.I,
            ),
            re.compile(
                r"\bdo\s+i\s+have\s+(?:anything\s+(?:going\s+on|planned|booked|on)|"
                r"an?\s+(?:open\s+)?(?:slot|window|gap|time))\b.{0,40}\b"
                r"(?:today|tonight|tomorrow|morning|afternoon|evening|noon|monday|tuesday|"
                r"wednesday|thursday|friday|saturday|sunday|\d{1,2}\s*(?:am|pm))\b",
                re.I,
            ),
            re.compile(
                r"\bwhat\s+does\s+my\s+(?:day|morning|afternoon|evening|week|tomorrow)\s+look\s+like\b",
                re.I,
            ),
        ),
    ),
    _CapabilityProfile(
        tool_name="gmail_search",
        domain="email",
        intent_leaf="external_account_read",
        exemplars=(
            "did Clara get back to me yet",
            "did my flight confirmation come through yet",
            "did the landlord reply about renewing the lease",
            "did anyone respond to my message",
            "did the shipping tracking number arrive",
            "has the hotel receipt come in yet",
        ),
        concept_patterns=(
            re.compile(
                r"\b(?:did|has)\s+[A-Za-z][a-zA-Z0-9 '\-]{1,35}\s+"
                r"(?:get\s+back\s+to\s+me|reply|respond|write\s+back|follow\s+up)\b",
                re.I,
            ),
            re.compile(
                r"\b(?:did|has)\s+(?:my|the)\s+[a-zA-Z0-9 '\-]{2,40}\s+"
                r"(?:confirmation|receipt|invoice|ticket|tracking|itinerary|offer|quote)\s+"
                r"(?:come\s+through|arrive|land|show\s+up|come\s+in)\b",
                re.I,
            ),
        ),
    ),
    _CapabilityProfile(
        tool_name="research",
        domain="research",
        intent_leaf="research",
        exemplars=(
            "who won the NBA game last night",
            "did the Federal Reserve cut interest rates this month",
            "what is Bitcoin trading at right now",
            "how is NVDA doing in the market today",
            "is the new Claude or GPT model out yet",
            "who is the current CEO or prime minister",
            "what happened in the match yesterday",
        ),
        concept_patterns=(
            re.compile(
                r"\bwho\s+won\s+(?:the\s+)?[a-zA-Z0-9 '\-]{2,40}\b",
                re.I,
            ),
            re.compile(
                r"\b(?:what(?:'s| is)\s+[A-Za-z0-9$ ]{2,25}\s+(?:trading\s+at|priced\s+at|at\s+right\s+now)|"
                r"how\s+is\s+[A-Z]{2,6}\s+doing(?:\s+in\s+the\s+market)?\s+(?:today|right\s+now|this\s+week))\b",
                re.I,
            ),
            re.compile(
                r"\b(?:did\s+(?:the\s+)?(?:fed|federal\s+reserve|ecb|boj|congress|parliament|senate|apple|google|openai|anthropic|nvidia)\b|"
                r"is\s+the\s+new\s+[a-zA-Z0-9 .+\-]{2,35}\s+(?:out\s+yet|released\s+yet|available\s+yet))\b",
                re.I,
            ),
        ),
    ),
    _CapabilityProfile(
        tool_name="memory_search",
        domain="memory",
        intent_leaf="conversation",
        exemplars=(
            "what should I pack for my upcoming trip next week",
            "what is still hanging over my head from earlier this week",
            "what errands are still on my plate",
            "what was the name of that coffee spot I saved for Portugal",
            "what neighborhood did my sister suggest",
            "what did we decide about the project",
            "what do you remember about my preferences",
            "do you recall my preferred airline",
            "search your memory for what I said about Kyoto hotels",
        ),
        concept_patterns=(
            re.compile(
                r"\b(?:still\s+(?:hanging\s+over\s+my\s+head|on\s+my\s+plate|left\s+on\s+my\s+plate|pending)|"
                r"(?:spot|place|cafe|coffee|restaurant|photo|picture|image|screenshot|note|memo|voice\s+memo|voice\s+note|pdf|document|file|link)\s+i\s+(?:saved|sent|shared|uploaded|attached)|"
                r"in\s+my\s+(?:apartment\s+)?(?:lease|pdf|document|summary|photo|voice\s+memo|voice\s+note)|"
                r"what\s+do\s+you\s+remember\s+about\b|"
                r"do\s+you\s+recall\s+(?:my|our|what)\b|"
                r"search\s+(?:your|my)\s+memory\s+for\b|"
                r"what\s+(?:neighborhood|place|book|spot|restaurant)\s+did\s+my\s+"
                r"(?:sister|brother|friend|buddy|partner|teammate|boss|coworker)\s+"
                r"(?:suggest|recommend|mention|say))\b",
                re.I,
            ),
            re.compile(
                r"\bwhat\s+should\s+i\s+pack\s+for\s+(?:my\s+)?(?:upcoming\s+)?(?:trip|vacation|flight|travel)\b",
                re.I,
            ),
        ),
    ),
    _CapabilityProfile(
        tool_name="reminder_list",
        domain="reminders",
        intent_leaf="reminder",
        exemplars=(
            "what errands are still on my plate",
            "anything I am supposed to do soon",
            "what is due later today",
            "did I set anything for tonight",
        ),
        concept_patterns=(
            re.compile(
                r"\b(?:what\s+errands|anything\s+i(?:'m| am)\s+supposed\s+to\s+do|"
                r"what(?:'s| is)\s+due\s+(?:soon|today|tonight|tomorrow|this\s+week))\b",
                re.I,
            ),
        ),
    ),
    _CapabilityProfile(
        tool_name="home_status",
        domain="home",
        intent_leaf="device_state_read",
        exemplars=(
            "did I leave anything running in the apartment",
            "is the bedroom warm right now or still cool",
            "is anything still on at home",
            "how warm is the living room right now",
        ),
        concept_patterns=(
            re.compile(
                r"\b(?:leave\s+anything\s+(?:on|running)|anything\s+(?:still\s+)?(?:on|running))\s+"
                r"(?:in\s+the\s+(?:apartment|flat|house|room|kitchen|bedroom|living\s+room)|at\s+home)\b",
                re.I,
            ),
            re.compile(
                r"\bis\s+the\s+(?:bedroom|living\s+room|apartment|flat|office|kitchen|study|room)\s+"
                r"(?:warm|hot|cold|cool|chilly|freezing|dark|bright|humid)\b",
                re.I,
            ),
        ),
    ),
    _CapabilityProfile(
        tool_name="places_search",
        domain="places",
        intent_leaf="navigation",
        exemplars=(
            "where can I grab decent espresso nearby right now",
            "any late-night ramen spots open around Causeway Bay",
            "find a quiet cafe near Central",
            "good dinner spots around here open late",
        ),
        concept_patterns=(
            re.compile(
                r"\b(?:where\s+can\s+i\s+(?:grab|get|find)|any\s+(?:good|decent|late[- ]night|quiet|open)\s+)"
                r"[a-zA-Z0-9 '\-]{2,35}\b.{0,30}\b(?:nearby|around\s+here|near\s+[A-Z]|around\s+[A-Z]|open\s+(?:now|late|around))\b",
                re.I,
            ),
        ),
    ),
    _CapabilityProfile(
        tool_name="bus_arrivals",
        domain="transit",
        intent_leaf="navigation",
        exemplars=(
            "when is the next 968 heading into Central",
            "how long till the next A11 leaves for the airport",
            "when does the next 101 arrive",
        ),
        concept_patterns=(
            re.compile(
                r"\b(?:when(?:'s| is)\s+the\s+next|how\s+long\s+(?:till|until)\s+the\s+next)\s+"
                r"[A-Z]?\d{1,3}[A-Z]?\b",
                re.I,
            ),
        ),
    ),
    _CapabilityProfile(
        tool_name="network_speed",
        domain="system",
        intent_leaf="local_system_inspection",
        exemplars=(
            "is my wifi crawling right now or is it just this site",
            "why is my connection so slow right now",
            "is my internet lagging today",
        ),
        concept_patterns=(
            re.compile(
                r"\b(?:wi-?fi|internet|connection|broadband)\s+"
                r"(?:crawling|lagging|sluggish|slow|dragging|acting\s+up)\b",
                re.I,
            ),
        ),
    ),
    _CapabilityProfile(
        tool_name="ram_usage",
        domain="system",
        intent_leaf="local_system_inspection",
        exemplars=(
            "why does my box feel sluggish am I running low on juice",
            "is my server struggling or overloaded right now",
            "is my machine running low on headroom",
        ),
        concept_patterns=(
            re.compile(
                r"\b(?:my\s+(?:box|machine|server|host|rig)|the\s+(?:box|server))\s+"
                r"(?:feel(?:s|ing)?\s+(?:sluggish|slow|bogged\s+down|heavy)|"
                r"(?:struggling|overloaded|choking))\b|"
                r"\brunning\s+low\s+on\s+(?:juice|headroom|resources)\b",
                re.I,
            ),
        ),
    ),
    _CapabilityProfile(
        tool_name="dashboard_snapshot",
        domain="health",
        intent_leaf="health",
        exemplars=(
            "are all your gears spinning cleanly right now",
            "are all your systems green right now",
            "are your background workers behaving today",
        ),
        concept_patterns=(
            re.compile(
                r"\b(?:all\s+your\s+(?:gears|systems|services|workers|engines)\s+"
                r"(?:spinning|green|healthy|behaving|up|cleanly)|"
                r"everything\s+under\s+your\s+hood\s+(?:ok|okay|healthy|good))\b",
                re.I,
            ),
        ),
    ),
    _CapabilityProfile(
        tool_name="schwab_portfolio",
        domain="portfolio",
        intent_leaf="external_account_read",
        exemplars=(
            "am I up or down in my brokerage account this week",
            "how are my investments looking today",
            "how is my brokerage account doing this week",
            "give me a quick snapshot of my investment portfolio",
            "what are my current schwab holdings looking like",
        ),
        concept_patterns=(
            re.compile(
                r"\b(?:am\s+i\s+up\s+or\s+down|how\s+are\s+my\s+investments|"
                r"my\s+brokerage\s+account|my\s+trading\s+account|"
                r"schwab\s+holdings|portfolio\s+balance|investment\s+portfolio)\b",
                re.I,
            ),
        ),
    ),
    _CapabilityProfile(
        tool_name="observatory_project_analytics",
        domain="analytics",
        intent_leaf="project_analytics",
        exemplars=(
            "how healthy has our codebase activity been lately",
            "break down the repo metrics and commit velocity",
            "give me a quick pulse on project analytics and engineering throughput",
            "how is the overall health and activity of our repository looking",
        ),
        concept_patterns=(
            re.compile(
                r"\b(?:codebase\s+activity|commit\s+velocity|repo(?:sitory)?\s+(?:metrics|health|activity|analytics)|"
                r"engineering\s+throughput|project\s+analytics)\b",
                re.I,
            ),
        ),
    ),
    _CapabilityProfile(
        tool_name="market_research",
        domain="finance",
        intent_leaf="market_research",
        exemplars=(
            "give me a competitive market research breakdown on AI chips",
            "do a market research report on semiconductor stocks",
            "analyze market trends for tech stocks",
        ),
        concept_patterns=(
            re.compile(
                r"\b(?:market\s+research|market\s+trends|semiconductor\s+stocks|competitive\s+market)\b",
                re.I,
            ),
        ),
    ),
    _CapabilityProfile(
        tool_name="hardware",
        domain="system",
        intent_leaf="system_specs",
        exemplars=(
            "what are the system specs and hardware details on this machine",
            "check server hardware specs and disk space",
            "how much memory and CPU are we using on this machine",
        ),
        concept_patterns=(
            re.compile(
                r"\b(?:hardware\s+specs?|system\s+specs?|disk\s+space|memory\s+and\s+cpu)\b",
                re.I,
            ),
        ),
    ),
    _CapabilityProfile(
        tool_name="letta_engineering_skill",
        domain="engineering",
        intent_leaf="architecture_review",
        exemplars=(
            "poke holes in this architecture before we merge",
            "critique our test plan and point out blind spots",
            "review this code change for subtle concurrency bugs",
            "take a critical look at this system architecture",
        ),
        concept_patterns=(
            re.compile(
                r"\b(?:poke\s+holes\s+in|critique|review)\b.{0,40}\b"
                r"(?:architecture|test\s+plan|code\s+change|code\s+snippet)\b|"
                r"\bletta\s+engineering\b",
                re.I,
            ),
        ),
    ),
    _CapabilityProfile(
        tool_name="letta_operations_skill",
        domain="operations",
        intent_leaf="incident_triage",
        exemplars=(
            "our checkout service latency jumped help me diagnose it",
            "we are seeing a worker outage help me triage the failure",
            "p95 latency is spiking in the background service diagnose please",
            "help me triage this sudden API service failure",
        ),
        concept_patterns=(
            re.compile(
                r"\b(?:diagnose|triage|investigate)\b.{0,45}\b"
                r"(?:service|outage|failure|latency|spike|spiking)\b|"
                r"\b(?:service|worker|api)\b.{0,45}\b(?:outage|latency|spiking|failure)\b|"
                r"\bletta\s+operations\b",
                re.I,
            ),
        ),
    ),
    _CapabilityProfile(
        tool_name="letta_workflow_skill",
        domain="workflow",
        intent_leaf="workflow_design",
        exemplars=(
            "design a cleaner agent workflow for parallel subagents",
            "compare two different agent tool setups for our repo",
            "review our coding harness and recommend improvements",
            "what is the best way to structure our agent setup",
        ),
        concept_patterns=(
            re.compile(
                r"\b(?:agent\s+workflow|agent\s+setup|agent\s+tools?|coding\s+harness|"
                r"parallel\s+subagents|letta\s+workflow)\b",
                re.I,
            ),
        ),
    ),
)


class _SemanticToolIndex:
    """In-memory TF-IDF + lazy dense-embedding index over read-only exemplars."""

    def __init__(self, profiles: Sequence[_CapabilityProfile]) -> None:
        self._profiles = tuple(profiles)
        self._lock = threading.Lock()
        self._dense_model: str = ""
        self._dense_vectors: dict[str, list[tuple[float, ...]]] = {}

        # Precompute lightweight TF-IDF exemplar vectors (<0.2ms build time).
        doc_freq: dict[str, int] = {}
        raw_docs: list[tuple[str, list[str]]] = []
        for profile in self._profiles:
            for ex in profile.exemplars:
                toks = _tokenize(ex)
                raw_docs.append((profile.tool_name, toks))
                for tok in set(toks):
                    doc_freq[tok] = doc_freq.get(tok, 0) + 1
        total_docs = max(1, len(raw_docs))
        self._idf: dict[str, float] = {
            tok: math.log((total_docs + 1.0) / (df + 1.0)) + 1.0
            for tok, df in doc_freq.items()
        }
        self._tfidf_by_tool: dict[str, list[dict[str, float]]] = {}
        for tool_name, toks in raw_docs:
            vec = self._to_tfidf(toks)
            if vec:
                self._tfidf_by_tool.setdefault(tool_name, []).append(vec)

    def _to_tfidf(self, tokens: Sequence[str]) -> dict[str, float]:
        if not tokens:
            return {}
        counts: dict[str, int] = {}
        for tok in tokens:
            counts[tok] = counts.get(tok, 0) + 1
        weighted = {
            tok: (1.0 + math.log(cnt)) * self._idf.get(tok, 1.5)
            for tok, cnt in counts.items()
        }
        norm = math.sqrt(sum(v * v for v in weighted.values()))
        if norm <= 0.0:
            return {}
        return {k: v / norm for k, v in weighted.items()}

    @staticmethod
    def _sparse_cosine(left: dict[str, float], right: dict[str, float]) -> float:
        if not left or not right:
            return 0.0
        if len(left) > len(right):
            left, right = right, left
        return sum(val * right.get(tok, 0.0) for tok, val in left.items())

    def _ensure_dense_vectors(self) -> dict[str, list[tuple[float, ...]]]:
        if not embeddings_enabled():
            return {}
        model = active_embedding_model()
        with self._lock:
            if self._dense_model == model and self._dense_vectors:
                return self._dense_vectors
            vectors: dict[str, list[tuple[float, ...]]] = {}
            for profile in self._profiles:
                vecs: list[tuple[float, ...]] = []
                for ex in profile.exemplars:
                    vec = embed_text(ex)
                    if vec is not None:
                        vecs.append(vec)
                if vecs:
                    vectors[profile.tool_name] = vecs
            self._dense_model = model
            self._dense_vectors = vectors
            return vectors

    def reset_dense_cache(self) -> None:
        with self._lock:
            self._dense_model = ""
            self._dense_vectors = {}

    def discover(
        self,
        text: str,
        *,
        available_tools: Iterable[str] | None = None,
        min_score: float = 0.58,
        max_results: int = 4,
        owner_id: str | None = None,
    ) -> tuple[SemanticToolMatch, ...]:
        clean = str(text or "").strip()
        if not clean or len(clean.split()) < 4:
            return ()
        if (
            _MUTATING_INTENT.search(clean)
            or _NON_TOOL_CONVERSATION.search(clean)
            or _VENTING_STATEMENT.search(clean)
            or _PHYSICS_OR_TRIVIA_WHY.search(clean)
        ):
            return ()

        allowed = set(available_tools) if available_tools is not None else None
        query_tfidf = self._to_tfidf(_tokenize(clean))

        dense_by_tool = self._ensure_dense_vectors()
        query_dense = embed_text(clean) if dense_by_tool else None

        reliability_priors: dict[str, float] = {}
        past_tool_boost: dict[str, float] = {}
        if owner_id:
            try:
                from agent.tooling.trajectory_bank import (
                    retrieve_similar_trajectories,
                    tool_reliability_priors,
                )

                reliability_priors = tool_reliability_priors(owner_id)
                for sim, traj in retrieve_similar_trajectories(
                    owner_id, clean, limit=3, min_similarity=0.55
                ):
                    for tname in traj.tools:
                        past_tool_boost[tname] = max(
                            past_tool_boost.get(tname, 0.0), min(0.12, sim * 0.14)
                        )
            except Exception:
                pass

        matches: list[SemanticToolMatch] = []
        for profile in self._profiles:
            if allowed is not None and profile.tool_name not in allowed:
                continue

            concept_hit = any(pat.search(clean) for pat in profile.concept_patterns)
            lexical_best = 0.0
            if query_tfidf:
                for ex_vec in self._tfidf_by_tool.get(profile.tool_name, ()):
                    sim = self._sparse_cosine(query_tfidf, ex_vec)
                    if sim > lexical_best:
                        lexical_best = sim

            dense_best = 0.0
            if query_dense is not None:
                for ex_dense in dense_by_tool.get(profile.tool_name, ()):
                    sim = cosine_similarity(query_dense, ex_dense)
                    if sim > dense_best:
                        dense_best = sim

            score = 0.0
            reasons: list[str] = []
            if concept_hit:
                score = max(score, 0.82 + min(0.15, lexical_best * 0.25))
                reasons.append("concept")
            if dense_best >= 0.72:
                score = max(score, min(0.96, dense_best))
                reasons.append(f"dense:{dense_best:.2f}")
            if lexical_best >= 0.58:
                score = max(score, min(0.88, lexical_best * 1.05))
                reasons.append(f"lexical:{lexical_best:.2f}")

            boost = past_tool_boost.get(profile.tool_name, 0.0)
            if boost > 0.0 and (
                score > 0.0
                or lexical_best >= 0.35
                or dense_best >= 0.58
                or boost >= 0.09
            ):
                score = min(0.98, max(score, 0.52) + boost)
                reasons.append("trajectory")
            if score > 0.0 and profile.tool_name in reliability_priors:
                score = min(0.98, score * reliability_priors[profile.tool_name])

            if score >= min_score:
                matches.append(
                    SemanticToolMatch(
                        tool_name=profile.tool_name,
                        domain=profile.domain,
                        intent_leaf=profile.intent_leaf,
                        score=round(score, 3),
                        reason="+".join(reasons) or "semantic",
                    )
                )

        matches.sort(key=lambda item: item.score, reverse=True)
        return tuple(matches[: max(1, int(max_results))])


_INDEX = _SemanticToolIndex(_CAPABILITY_PROFILES)


def discover_semantic_tools(
    text: str,
    *,
    available_tools: Iterable[str] | None = None,
    min_score: float = 0.58,
    max_results: int = 4,
    owner_id: str | None = None,
) -> tuple[SemanticToolMatch, ...]:
    """Return ranked read-only tool candidates matching implicit user intent."""
    return _INDEX.discover(
        text,
        available_tools=available_tools,
        min_score=min_score,
        max_results=max_results,
        owner_id=owner_id,
    )


def reset_semantic_tool_index() -> None:
    """Clear cached dense exemplar vectors (useful after embedder changes in tests)."""
    _INDEX.reset_dense_cache()


__all__ = [
    "SemanticToolMatch",
    "discover_semantic_tools",
    "reset_semantic_tool_index",
]
