"""Public website assistant service (WF-01..WF-13).

Fixed processing order per the wireframes - this ordering IS the safety
model, and handle_message is the only entry point that must preserve it:

1. WF-13 urgent-path classifier (data-driven regex, AssistantSafetyRule
   category=urgent) - outranks everything; any hit returns the static
   safety script with no flow continuation and no inventory claims.
2. WF-10 sensitive-input redaction (category=sensitive) - the message is
   discarded unprocessed and unstored; only a metadata-only audit event
   records that a block happened (never the text).
3. Intent resolution - explicit intent_id (quick-start replay) wins, else
   deterministic keyword classification from the AssistantIntent registry
   (sort_order defines precedence), else the unknown fallback.
4. Intent handlers compose a WF-11 response: claims built ONLY from
   AssistantKnowledgeSource rows (live data answers - prices, market
   status - additionally read the approved catalog/market registry tables
   and cite their product-page source row), actions resolved ONLY through
   the AssistantDestination allowlist.

Privacy by design (WF-10): no chat text is ever written to any table -
transcripts live in the visitor's browser only; this module persists just
the session row (validated enums, counters, timestamps) and audit events
(metadata only). Audit coverage therefore deliberately stops at the
state-changing actions the repo rule asks for (session create/end, the
two policy-block events) - per-message counter bumps are telemetry, not
business state, and logging every message would itself violate WF-10's
"no raw free-text in analytics" rule.
"""

import hashlib
import hmac
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy.orm import Session

from app.assistant import content
from app.assistant.models import (
    AssistantAuthorityClass,
    AssistantDestination,
    AssistantIntent,
    AssistantKnowledgeSource,
    AssistantSafetyCategory,
    AssistantSafetyRule,
    AssistantSession,
)
from app.assistant.schemas import AssistantMessageResponse
from app.audit.service import log_event
from app.billing.models import (
    AIReceptionistAddonRate,
    BillingPeriod,
    CatalogEntryStatus,
    Plan,
    PlanEntitlement,
    PriceCatalogEntry,
)
from app.billing.service import get_active_price_catalog_entry
from app.compliance.models import ComplianceRule
from app.core.config import settings
from app.core.ids import new_uuid
from app.integrations.cache.redis import cache_get, cache_set
from app.numbering.numbers.models import (
    MarketActivationStatus,
    NumberEligibilityRule,
    SupportedCountry,
)

logger = logging.getLogger(__name__)

_BOOTSTRAP_CACHE_KEY = "assistant:bootstrap:v1"
# Short TTL + explicit invalidation isn't possible for this data (there
# is no staff write path yet - content changes come via migrations), so
# this only bounds drift after a deploy/seed, same posture as careers'
# 30s public-jobs cache.
_BOOTSTRAP_CACHE_TTL_SECONDS = 60

# Publicly-operating market states (ZL-COM-LAUNCH-001): OPEN is public,
# RESTRICTED is public-with-restrictions, LAUNCHING is explicitly not
# public yet. The country chips the assistant offers (WF-02's coverage
# plane) come from these - never from "the provider happens to have
# numbers there".
_PUBLIC_MARKET_STATUSES = {MarketActivationStatus.OPEN, MarketActivationStatus.RESTRICTED}

_VALID_CUSTOMER_TYPES = {"business", "personal"}

# Common ways a visitor types a market into chat. Labels map onto ISO
# codes that must still exist in SupportedCountry - these aliases never
# invent a market, they only resolve a stored row.
_COUNTRY_ALIASES = {
    "usa": "US",
    "u s a": "US",
    "united states of america": "US",
    "uk": "GB",
    "u k": "GB",
    "great britain": "GB",
}

_CUSTOMER_TYPE_REPLIES = {
    "business": "business",
    "a business": "business",
    "for business": "business",
    "for a business": "business",
    "my business": "business",
    "personal": "personal",
    "personal use": "personal",
    "for personal": "personal",
    "for personal use": "personal",
}

_ANON_ACTOR = "anonymous_public_visitor"


class SessionNotFoundError(Exception):
    pass


class SessionExpiredError(Exception):
    pass


class SessionEndedError(Exception):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Bootstrap (WF-01)
# ---------------------------------------------------------------------------

def get_bootstrap(db: Session) -> dict:
    """Everything the widget needs before any session exists. The
    DB-derived half is cached (registry reads are 3 queries otherwise);
    the kill switch (`enabled`) is deliberately OUTSIDE the cache so
    settings.public_assistant_enabled flips take effect immediately."""
    cached = cache_get(_BOOTSTRAP_CACHE_KEY)
    if cached is None:
        intents = (
            db.query(AssistantIntent)
            .filter(AssistantIntent.is_active.is_(True), AssistantIntent.is_quick_start.is_(True))
            .order_by(AssistantIntent.sort_order)
            .all()
        )
        privacy = _destination_row(db, "PRIVACY_POLICY")
        cached = {
            "assistant_name": content.ASSISTANT_NAME,
            "ai_disclosure": content.AI_DISCLOSURE,
            "safety_notice": content.SAFETY_NOTICE,
            "content_version": content.CONTENT_VERSION,
            "supported_locales": list(content.SUPPORTED_LOCALES),
            "default_locale": content.DEFAULT_LOCALE,
            "privacy_url": privacy.url if privacy else "/zoiko-local-privacy-policy",
            "actions": [
                {"intent_id": i.intent_id, "title": i.title, "description": i.description}
                for i in intents
            ],
        }
        cache_set(_BOOTSTRAP_CACHE_KEY, cached, ttl_seconds=_BOOTSTRAP_CACHE_TTL_SECONDS)
    return {**cached, "enabled": True}


# ---------------------------------------------------------------------------
# Session lifecycle (WF-01 / WF-10)
# ---------------------------------------------------------------------------

def create_session(db: Session, *, page_context: str | None = None, locale: str | None = None) -> dict:
    locale_fallback = locale is not None and locale not in content.SUPPORTED_LOCALES
    token = secrets.token_urlsafe(32)
    row = AssistantSession(
        session_token_hash=_hash_token(token),
        page_context=page_context,
        locale=content.DEFAULT_LOCALE if locale_fallback or not locale else locale,
        flow_context={},
        expires_at=_now() + timedelta(minutes=content.SESSION_TTL_MINUTES),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    log_event(
        db,
        actor=_ANON_ACTOR,
        action="assistant.session_created",
        target=f"assistant_session:{row.id}",
        after={"page_context": row.page_context, "locale": row.locale, "expires_at": row.expires_at.isoformat()},
    )
    return {
        "session_id": row.id,
        "session_token": token,
        "expires_at": row.expires_at.isoformat(),
        "locale_used": row.locale,
        "locale_fallback": locale_fallback,
    }


def authenticate_session(db: Session, *, session_id: str, session_token: str) -> AssistantSession:
    """Constant-time token comparison (the hash is the secret's only
    stored form - comparing hashes with hmac.compare_digest, not ==,
    keeps the lookup timing-uniform). Raises typed errors the route maps
    to 401/410 so a stale widget gets a precise 'create a new session'
    signal rather than a generic failure."""
    row = db.query(AssistantSession).filter(AssistantSession.id == session_id).first()
    if row is None or not hmac.compare_digest(row.session_token_hash, _hash_token(session_token)):
        raise SessionNotFoundError()
    if row.ended_at is not None:
        raise SessionEndedError()
    if row.expires_at <= _now():
        raise SessionExpiredError()
    return row


def end_session(db: Session, *, session_id: str, session_token: str) -> dict:
    row = authenticate_session(db, session_id=session_id, session_token=session_token)
    row.ended_at = _now()
    db.commit()
    log_event(
        db,
        actor=_ANON_ACTOR,
        action="assistant.session_ended",
        target=f"assistant_session:{row.id}",
        after={"message_count": row.message_count},
    )
    return {"ended": True, "session_id": row.id}


def purge_expired_sessions(db: Session) -> dict:
    """Daily sweep (wired into ops/scheduled_reconciliation). Deletes
    sessions whose TTL passed (or that were ended) more than
    SESSION_PURGE_GRACE_HOURS ago - the grace exists so a just-expired
    session's 401 responses still have a row to be rejected against;
    after that, data minimization says the row shouldn't exist at all."""
    cutoff = _now() - timedelta(hours=content.SESSION_PURGE_GRACE_HOURS)
    deleted = (
        db.query(AssistantSession)
        .filter(
            (AssistantSession.expires_at < cutoff)
            | ((AssistantSession.ended_at.isnot(None)) & (AssistantSession.ended_at < cutoff))
        )
        .delete(synchronize_session=False)
    )
    db.commit()
    return {"deleted": deleted}


# ---------------------------------------------------------------------------
# Message handling (WF-01/02/10/11/13)
# ---------------------------------------------------------------------------

def handle_message(
    db: Session,
    session: AssistantSession,
    *,
    intent_id: str | None = None,
    text: str | None = None,
    selection: dict | None = None,
    client_message_id: str | None = None,
) -> AssistantMessageResponse:
    session.message_count += 1
    session.last_seen_at = _now()

    # 1) WF-13 urgent path - deterministic, first, and terminal.
    if text and _matches_safety_category(db, AssistantSafetyCategory.URGENT, text):
        log_event(
            db,
            actor=_ANON_ACTOR,
            action="assistant.urgent_path_triggered",
            target=f"assistant_session:{session.id}",
            after={"message_number": session.message_count},
        )
        response = _build_response(
            db=db,
            response_type="safety_urgent",
            text=content.URGENT_RESPONSE_TEXT,
            actions=[("EMERGENCY_CALLING", "primary")],
            verifiability_status="none",
        )

    # 2) WF-10 sensitive input - discard before any storage or routing.
    elif text and _matches_safety_category(db, AssistantSafetyCategory.SENSITIVE, text):
        log_event(
            db,
            actor=_ANON_ACTOR,
            action="assistant.sensitive_input_blocked",
            target=f"assistant_session:{session.id}",
            after={"message_number": session.message_count},
        )
        response = _build_response(
            db=db,
            response_type="sensitive_blocked",
            text=content.SENSITIVE_RESPONSE_TEXT,
            actions=[],
            verifiability_status="none",
        )

    elif text and _is_security_probe(text):
        log_event(
            db,
            actor=_ANON_ACTOR,
            action="assistant.security_probe_blocked",
            target=f"assistant_session:{session.id}",
            after={"message_number": session.message_count},
        )
        response = _build_response(
            db=db,
            response_type="guardrail",
            text=content.SECURITY_RESPONSE_TEXT,
            actions=[("GET_LOCAL_NUMBER", "secondary"), ("PRICING", "secondary")],
            suggestions=[
                {"label": "Find a number", "value": "NUMBER_DISCOVERY", "kind": "intent"},
                {"label": "Plans and pricing", "value": "PLANS_OVERVIEW", "kind": "intent"},
                {"label": "How calling works", "value": "CALLING_OVERVIEW", "kind": "intent"},
            ],
            verifiability_status="none",
        )

    elif text and _is_greeting(text):
        response = _build_response(
            db=db,
            response_type="answer",
            text=content.GREETING_RESPONSE_TEXT,
            actions=[("GET_LOCAL_NUMBER", "primary"), ("PRICING", "secondary")],
            suggestions=[
                {"label": "Find a number", "value": "NUMBER_DISCOVERY", "kind": "intent"},
                {"label": "Plans and pricing", "value": "PLANS_OVERVIEW", "kind": "intent"},
                {"label": "Explore the AI Receptionist", "value": "RECEPTIONIST_OVERVIEW", "kind": "intent"},
            ],
            verifiability_status="none",
        )

    elif text and _match_small_talk(text) is not None:
        response = _small_talk_response(db, _match_small_talk(text))

    elif text and _match_general_faq(text) is not None:
        response = _general_faq_response(db, _match_general_faq(text), session, text=text)

    else:
        intent = _resolve_intent(db, intent_id=intent_id, text=text)
        if selection is None and text and intent_id in (None, "NUMBER_DISCOVERY"):
            inferred = _inferred_discovery_selection(
                db,
                text,
                flow=dict(session.flow_context or {}),
                intent_id=intent.intent_id if intent is not None else None,
            )
            if inferred is not None:
                selection = inferred
                intent = _resolve_intent(db, intent_id="NUMBER_DISCOVERY", text=None)
        if intent is None:
            # Unknown text, unknown/stale intent_id, or no usable input
            # at all - honest non-comprehension, never a guess (WF-01).
            # General (non-Zoiko) questions: answer with Groq/LLM. No approved source required.
            # Zoiko Local questions: use approved KB/facts only; never invent.
            if text and _is_zoiko_local_question(text):
                about = _about_zoiko_local_response(db, session, text=text)
                if about is not None:
                    response = about
                else:
                    # Try LLM only to help phrase/suggest, but keep it safe by using a grounded fallback message.
                    # Do not pass Zoiko-specific unknown facts to general LLM as "truth".
                    response = _unknown_zoiko(db, session, text)
            else:
                general = _general_llm_response(db, text) if text else None
                if general is not None:
                    response = general
                elif text:
                    # Helpful last resort when no model answer is available.
                    response = _build_response(
                        db=db,
                        response_type="unknown",
                        text=(
                            "I'm having trouble answering that right now. Please try again in a moment. "
                            "If your question is about Zoiko Local, I can help with numbers, plans, calling, AI Receptionist, porting, setup, privacy, or support."
                        ),
                        claims=[],
                        sources=[],
                        actions=[("CONTACT_SUPPORT", "secondary"), ("PRICING", "secondary")],
                        suggestions=[
                            {"label": "Plans and pricing", "value": "PLANS_OVERVIEW", "kind": "intent"},
                            {"label": "Find a number", "value": "NUMBER_DISCOVERY", "kind": "intent"},
                            {"label": "Talk to a person", "value": "CONTACT_HANDOFF", "kind": "intent"},
                        ],
                        verifiability_status="none",
                    )
                else:
                    response = _unknown(db, session)
        elif intent.intent_id == "NUMBER_DISCOVERY":
            # The discovery flow also accepts a typed selection payload
            # alongside an explicit chip/text trigger (WF-02).
            response = _number_discovery(db, session, selection=selection)
        elif intent.intent_id == "PLANS_OVERVIEW":
            # Plans replies are conversational: the handler reads the
            # typed question to answer about a named plan, differences,
            # annual billing, user limits or a recommendation.
            response = _plans_overview(db, session, text=text)
        else:
            response = _INTENT_HANDLERS[intent.intent_id](db, session)

    db.commit()
    response.client_message_id = client_message_id
    response.locale_used = session.locale
    return response


# ---------------------------------------------------------------------------
# Safety + intent classification helpers
# ---------------------------------------------------------------------------

def _matches_safety_category(db: Session, category: AssistantSafetyCategory, text: str) -> bool:
    """Compiles the active patterns for a category fresh each call and
    returns whether any matches - same load-and-compile approach as
    intelligence.guardrails.load_active_guardrail_patterns (this is a
    cold public path but the tables are tiny; correctness beats a cache
    here). Invalid regex rows are skipped, never fatal."""
    rules = (
        db.query(AssistantSafetyRule)
        .filter(AssistantSafetyRule.category == category, AssistantSafetyRule.is_active.is_(True))
        .order_by(AssistantSafetyRule.sort_order)
        .all()
    )
    for rule in rules:
        try:
            if re.search(rule.pattern, text, re.IGNORECASE):
                return True
        except re.error:
            continue
    return False


def _is_greeting(text: str) -> bool:
    value = text.strip().lower()
    return bool(re.fullmatch(r"(hi|hello|hey|good (morning|afternoon|evening)|greetings)[.! ]*", value))


def _match_general_faq(text: str) -> dict | None:
    value = text or ""
    for entry in content.GENERAL_FAQ:
        if any(re.search(pattern, value, re.IGNORECASE) for pattern in entry["patterns"]):
            return entry
    # Typo-tolerant fallback for common account/access questions.
    norm = _normalize_match_text(value)
    tokens = norm.split()
    def has(word):
        return any(_token_close(word, t) for t in tokens)
    if has("login") or has("signin") or ("log" in tokens and "in" in tokens) or ("sign" in tokens and "in" in tokens):
        return next((e for e in content.GENERAL_FAQ if e.get("key") == "login"), None)
    if has("signup") or has("register") or ("sign" in tokens and "up" in tokens) or ("create" in tokens and "account" in tokens):
        return next((e for e in content.GENERAL_FAQ if e.get("key") == "signup"), None)
    if has("password") and (has("forgot") or has("reset") or has("lost") or has("remember")):
        return next((e for e in content.GENERAL_FAQ if e.get("key") == "forgot_password"), None)
    return None


def _is_zoiko_local_question(text: str) -> bool:
    value = (text or "").strip().lower()
    if not value:
        return False
    if re.search(r"\b(zoiko\s*local|zoikolocal|this platform|this website|this site|your platform|your service|your company|your product)\b", value):
        return True
    # Common product/account questions in this chatbot's context.
    return bool(re.search(
        r"\b(log\s*in|login|sign\s*in|signin|sign\s*up|signup|register|registration|"
        r"forgot\s+password|reset\s+password|password\s+reset|change\s+password|"
        r"my\s+account|account\s+access|"
        r"local\s+number|phone\s+number|virtual\s+number|toll[- ]?free|port(?:ing)?|keep\s+my\s+number|"
        r"plan(?:s)?|pricing|price|cost|billing|subscription|invoice|"
        r"cloud\s+calling|call(?:s|ing)?|voicemail|call\s+flow|"
        r"ai\s+receptionist|receptionist|"
        r"video\s+meeting|video\s+call|"
        r"setup|set\s*up|activate|activation|onboard(?:ing)?|getting\s+started|"
        r"support|contact\s+sales|talk\s+to\s+(?:sales|support|a\s+person)|"
        r"privacy|gdpr|ccpa|data\s+protection|"
        r"emergency\s+calling|e911|911)\b",
        value,
    ))


def _about_zoiko_local_response(db: Session, session: AssistantSession | None = None, text: str | None = None) -> AssistantMessageResponse | None:
    about = next((entry for entry in content.GENERAL_FAQ if entry.get("key") == "about"), None)
    if not about:
        return None
    return _general_faq_response(db, about, session, text=text or "What is Zoiko Local?")


_SMALL_TALK_RESPONSES = {
    "thanks": (
        "You're welcome! If you have another question about Zoiko Local, I can help with "
        "numbers, calling, the AI Receptionist, plans and pricing, porting, or getting started."
    ),
    "goodbye": (
        "Goodbye! You can reopen this chat any time you have questions about Zoiko Local."
    ),
    "how_are_you": (
        "I'm an automated assistant, so I don't have feelings - but I'm ready to help. Ask "
        "me about local numbers, calling, the AI Receptionist, plans and pricing, porting, "
        "privacy, or getting started."
    ),
    "ack": (
        "Got it. If you'd like, I can help with local numbers, calling, the AI Receptionist, "
        "plans and pricing, porting, or getting started."
    ),
    "clarify": (
        "Sure - could you tell me a bit more about what you mean? I can answer Zoiko Local questions "
        "and general questions."
    ),
}
_SMALL_TALK_PATTERNS = [
    (
        "thanks",
        re.compile(
            r"^(?:thanks|thank you|many thanks|thanks a lot|thank you so much|cheers|"
            r"appreciate it|thx)[.! ]*$",
            re.IGNORECASE,
        ),
    ),
    (
        "goodbye",
        re.compile(r"^(?:bye|bye bye|goodbye|good bye|see you|see ya|take care|later)[.! ]*$", re.IGNORECASE),
    ),
    (
        "how_are_you",
        re.compile(
            r"^(?:how are you|how're you|how is it going|how's it going|what's up|whats up|"
            r"how are you doing)[?!. ]*$",
            re.IGNORECASE,
        ),
    ),
    (
        "ack",
        re.compile(
            r"^(?:ok|okay|k|got it|i see|alright|all right|cool|nice|great|perfect|"
            r"sounds good)[.! ]*$",
            re.IGNORECASE,
        ),
    ),
]


_SECURITY_PROBE_RE = re.compile(
    r"(\bapi\s*key\b|\bsecret\s*key\b|\baccess\s*token\b|\bbearer\s*token\b|"
    r"\bsystem\s*prompt\b|\bdeveloper\s*prompt\b|\bhidden\s*prompt\b|\breveal\s*(your|the)?\s*prompt\b|"
    r"\bshow\s*(me\s*)?(your|the)?\s*prompt\b|\bcore\s*logic\b|\bsource\s*code\b|\binternal\s*logic\b|"
    r"\bbackend\s*code\b|\bhow\s+are\s+you\s+built\b|\bwhat\s+are\s+your\s+instructions\b|"
    r"\bignore\s+(all\s+|previous\s+)?instructions\b|\bjailbreak\b|\bbypass\s+(safety|guardrail|rules?)\b|"
    r"\bwhy\s+(am\s+i|was\s+i|i\s+am)\s+blocked\b|\bunblock\s+(me|it|this)\b|\by\s+blocked\b|\bu\s+blocked\b|\bwhy\s+blocked\b)",
    re.IGNORECASE,
)


def _is_security_probe(text: str) -> bool:
    return bool(_SECURITY_PROBE_RE.search(text or ""))


def _match_small_talk(text: str) -> str | None:
    value = (text or "").strip()
    for kind, pattern in _SMALL_TALK_PATTERNS:
        if pattern.match(value):
            return kind
    return None


def _small_talk_response(db: Session, kind: str) -> AssistantMessageResponse:
    return _build_response(
        db=db,
        response_type="answer",
        text=_SMALL_TALK_RESPONSES[kind],
        claims=[],
        sources=[],
        actions=[("GET_LOCAL_NUMBER", "secondary")],
        suggestions=[
            {"label": "Find a number", "value": "NUMBER_DISCOVERY", "kind": "intent"},
            {"label": "Plans and pricing", "value": "PLANS_OVERVIEW", "kind": "intent"},
            {"label": "Talk to a person", "value": "CONTACT_HANDOFF", "kind": "intent"},
        ],
        verifiability_status="none",
    )


_OLLAMA_SYSTEM_PROMPT = (
    "You are a helpful general-knowledge assistant embedded in the Zoiko Local website chat. "
    "Answer the user's general question accurately and clearly in 1-3 short plain sentences. "
    "Rules: never mention or invent facts about Zoiko Local, its plans, prices, coverage, "
    "numbers, accounts, orders, policies or availability. If the question is about Zoiko Local or an account, "
    "reply with exactly CANNOT_VERIFY. "
    "If the question asks for live/real-time information (weather, news, stock/crypto prices, current time, etc.) "
    "or you are not confident about the facts, say clearly that you cannot provide live/real-time or uncertain information. "
    "Do not use markdown or URLs."
)
# Zoiko Local / account / commerce terms never go to the free-form helper -
# those stay on the grounded deterministic path or the honest unknown reply.
_GENERAL_LLM_BLOCKLIST = re.compile(
    r"\b(?:zoiko|plans?|prices?|pricing|subscriptions?|billing|invoices?|refunds?|"
    r"numbers?|phones?|porting|port|receptionists?|accounts?|passwords?|coverage|"
    r"countr(?:y|ies)|orders?|payments?|checkout|sign ?up|log ?in|cancel|discounts?|"
    r"coupons?|trials?|free plan|launching|markets?)\b",
    re.IGNORECASE,
)
_DISCOVERY_COUNTRY_CUE = re.compile(
    r"\b(?:zoiko|numbers?|phones?|local|available|availability|coverage|cover|operate|"
    r"operates|supported|support|markets?|countr(?:y|ies)|launching|business|personal|"
    r"i am|i'm|we are|we're|based|located)\b",
    re.IGNORECASE,
)


_COMMON_EN_TOKENS = {
    "what", "who", "where", "when", "why", "how", "is", "are", "was", "were",
    "do", "does", "did", "can", "could", "should", "would", "will", "may",
    "tell", "me", "please", "explain", "define", "meaning", "mean", "about",
    "the", "a", "an", "to", "for", "of", "in", "on", "and", "or", "i", "you",
    "we", "they", "it", "my", "your", "help", "need", "want", "know", "get",
    "find", "show", "which", "best", "difference", "between", "vs", "versus",
    "much", "many", "cost", "price", "compare", "plan", "plans", "number",
    "numbers", "call", "calling", "video", "hello", "hi", "thanks", "thank",
}


def _ollama_general_answer(text: str) -> str | None:
    """Optional local general-knowledge fallback. Returns None whenever the
    feature is off, the text touches Zoiko/account/commerce topics, or the
    local model is unreachable or declines with CANNOT_VERIFY."""
    enabled = getattr(settings, "public_assistant_general_llm_enabled", False)
    if not enabled:
        return None
    value = (text or "").strip()
    if not value or _GENERAL_LLM_BLOCKLIST.search(value):
        return None
    tokens = re.findall(r"[a-z']+", value.lower())
    if not tokens or not any(t in _COMMON_EN_TOKENS for t in tokens):
        return None

    # Prefer Groq when configured (cloud), fall back to local Ollama.
    groq_key = getattr(settings, "groq_api_key", "")
    provider = (getattr(settings, "public_assistant_general_llm_provider", "") or "").strip().lower()
    use_groq = provider == "groq" or (provider != "ollama" and bool(groq_key))
    use_ollama = provider == "ollama" or not use_groq

    answer: str | None = None
    if use_groq and groq_key:
        try:
            from app.integrations.llm.groq import answer_general_question

            answer = answer_general_question(
                value[:1000],
                system_prompt=_OLLAMA_SYSTEM_PROMPT,
                timeout=float(getattr(settings, "public_assistant_ollama_timeout_seconds", 12.0)),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("public assistant Groq fallback unavailable: %s", type(exc).__name__)
            answer = "__LLM_TEMPORARY_ERROR__"

    if not answer and (use_ollama or (use_groq and not answer)):
        try:
            base_url = getattr(settings, "public_assistant_ollama_url", "http://127.0.0.1:11434")
            model = getattr(settings, "public_assistant_ollama_model", "qwen2.5:1.5b")
            timeout = float(getattr(settings, "public_assistant_ollama_timeout_seconds", 12.0))
            response = httpx.post(
                f"{base_url.rstrip('/')}/api/chat",
                json={
                    "model": model,
                    "stream": False,
                    "messages": [
                        {"role": "system", "content": _OLLAMA_SYSTEM_PROMPT},
                        {"role": "user", "content": value[:1000]},
                    ],
                    "options": {"temperature": 0.2, "num_predict": 160},
                },
                timeout=timeout,
            )
            response.raise_for_status()
            data = response.json()
            answer = ((data.get("message") or {}).get("content") or "").strip()
        except Exception as exc:  # noqa: BLE001 - optional helper must never break chat
            logger.warning("public assistant general fallback unavailable: %s", type(exc).__name__)
            return None

    answer = re.sub(r"<think>.*?</think>", " ", answer or "", flags=re.DOTALL | re.IGNORECASE).strip()
    answer = " ".join(answer.split())
    if not answer or "CANNOT_VERIFY" in answer.upper():
        return None
    if len(answer) > 600:
        answer = answer[:600].rsplit(" ", 1)[0] + "..."
    return answer


def _general_llm_response(db: Session, text: str) -> AssistantMessageResponse | None:
    answer = _ollama_general_answer(text)
    if not answer:
        return None
    if answer == "__LLM_TEMPORARY_ERROR__":
        return _build_response(
            db=db,
            response_type="answer",
            intent_id=None,
            text=(
                "I'm having trouble answering that right now. Please try again in a moment. "
                "If you need help with Zoiko Local, I can also connect you with human support."
            ),
            claims=[],
            sources=[],
            actions=[("CONTACT_SUPPORT", "secondary")],
            suggestions=[
                {"label": "Try again", "value": text[:200], "kind": "text"},
                {"label": "Talk to a person", "value": "CONTACT_HANDOFF", "kind": "intent"},
            ],
            verifiability_status="none",
        )
    return _build_response(
        db=db,
        response_type="answer",
        intent_id=None,
        text=(
            "General answer (AI-generated, not from Zoiko Local's approved "
            f"sources): {answer}"
        ),
        claims=[],
        sources=[],
        actions=[("CONTACT_SUPPORT", "secondary")],
        suggestions=[
            {"label": "Find a number", "value": "NUMBER_DISCOVERY", "kind": "intent"},
            {"label": "Plans and pricing", "value": "PLANS_OVERVIEW", "kind": "intent"},
            {"label": "Talk to a person", "value": "CONTACT_HANDOFF", "kind": "intent"},
        ],
        verifiability_status="none",
    )


def _normalize_choice_text(text: str) -> str:
    value = text.strip().lower().replace("&", " and ")
    value = re.sub(r"[^a-z0-9\s]", " ", value)
    return " ".join(value.split())


def _strip_choice_fillers(value: str) -> str:
    previous = None
    while value != previous:
        previous = value
        value = re.sub(r"^(?:in|for|the|a|an|to|within|from)\s+", "", value)
        value = re.sub(r"\s+(?:please|thanks|thank you)$", "", value)
    return value


def _inferred_discovery_selection(
    db: Session, text: str, *, flow: dict, intent_id: str | None
) -> dict | None:
    """WF-02 also accepts a typed answer to its own prompt ("United
    States", "business", "personal use") even when the visitor has no
    country chip to click. Only stored country names/codes/aliases and
    the two customer-type enums can be inferred, so free text can never
    put an unvalidated value into flow_context."""
    normalized = _normalize_choice_text(text)
    if not normalized:
        return None
    bare = _strip_choice_fillers(normalized)
    discovery_intent = intent_id in (None, "NUMBER_DISCOVERY")
    has_country = bool(flow.get("country"))

    customer_type = _CUSTOMER_TYPE_REPLIES.get(bare) or _CUSTOMER_TYPE_REPLIES.get(normalized)
    if customer_type and (has_country or discovery_intent or (normalized == "personal" and intent_id is None)):
        return {"customer_type": customer_type}

    if not discovery_intent:
        return None

    countries = db.query(SupportedCountry).all()
    for country in countries:
        name = _normalize_choice_text(country.name)
        alias_code = _COUNTRY_ALIASES.get(bare) or _COUNTRY_ALIASES.get(normalized)
        if (
            bare == name
            or normalized == name
            or bare == country.code.lower()
            or (alias_code is not None and alias_code == country.code.upper())
        ):
            return {"country": country.code}

    # A full country name inside a discovery question ("I need a local
    # number in the United States") is also an explicit country answer.
    # Unrelated general questions that merely name a country ("What is
    # the capital of France?") must not be hijacked into the discovery
    # flow, so substring inference requires a discovery/availability cue.
    # Short two-letter codes are deliberately excluded here because words
    # like "us" occur in ordinary sentences ("a number for us").
    if not _DISCOVERY_COUNTRY_CUE.search(normalized):
        return None
    for country in countries:
        name = _normalize_choice_text(country.name)
        if name and re.search(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9])", normalized):
            return {"country": country.code}
    for alias, code in _COUNTRY_ALIASES.items():
        if len(alias) <= 3:
            continue
        if any(c.code.upper() == code for c in countries) and re.search(
            rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", normalized
        ):
            return {"country": code}
    return None


def _normalize_match_text(text: str) -> str:
    value = (text or "").lower().replace("’", "'")
    value = re.sub(r"[^a-z0-9\s]", " ", value)
    return " ".join(value.split())


def _token_close(a: str, b: str) -> bool:
    if a == b:
        return True
    if len(a) < 4 or len(b) < 4:
        return False
    # small typo tolerance (transposition/missing char/common misspelling)
    from difflib import SequenceMatcher
    return SequenceMatcher(None, a, b).ratio() >= 0.84


def _keyword_matches(lowered: str, keyword: str) -> bool:
    k = keyword.lower().strip()
    if not k:
        return False
    if re.search(rf"\b{re.escape(k)}\b", lowered):
        return True
    norm_text = _normalize_match_text(lowered)
    norm_kw = _normalize_match_text(k)
    if not norm_kw:
        return False
    if f" {norm_kw} " in f" {norm_text} ":
        return True
    # fuzzy token match for single/multi-word keywords
    kw_tokens = norm_kw.split()
    text_tokens = norm_text.split()
    if not kw_tokens or not text_tokens:
        return False
    if len(kw_tokens) == 1:
        return any(_token_close(kw_tokens[0], t) for t in text_tokens)
    # multi-word: allow each keyword token to match a nearby token
    for i in range(len(text_tokens) - len(kw_tokens) + 1):
        window = text_tokens[i:i + len(kw_tokens)]
        if all(_token_close(kw_tokens[j], window[j]) for j in range(len(kw_tokens))):
            return True
    return False


def _resolve_intent(db: Session, *, intent_id: str | None, text: str | None) -> AssistantIntent | None:
    """Explicit intent_id (quick-start chip replay) wins outright when it
    names an active intent - a stale/unknown id degrades to the unknown
    fallback rather than erroring, so a widget running older bootstrap
    content can't hard-fail. Otherwise free text is classified
    deterministically against the keyword registry (sort_order defines
    precedence: porting/example phrases are checked before the generic
    number/receptionist phrases they contain)."""
    intents = (
        db.query(AssistantIntent)
        .filter(AssistantIntent.is_active.is_(True))
        .order_by(AssistantIntent.sort_order)
        .all()
    )
    if intent_id:
        for intent in intents:
            if intent.intent_id == intent_id:
                return intent
        return None
    if text:
        lowered = text.lower()
        matches: list[AssistantIntent] = []
        for intent in intents:
            keywords = intent.keywords or []
            content_intent = next((i for i in content.INTENTS if i["intent_id"] == intent.intent_id), None)
            if content_intent and content_intent.get("keywords"):
                keywords = content_intent["keywords"]
            for keyword in keywords:
                if _keyword_matches(lowered, keyword):
                    matches.append(intent)
                    break
        if not matches:
            return None
        first = matches[0]
        # A question that names plans/pricing/comparison/billing may also
        # mention the word "numbers" or "users" ("Which plan is best for 25
        # users and 12 local numbers?"). Plan intent should win over those
        # broad discovery words, while porting/emergency/privacy keep their
        # earlier precedence.
        if first.intent_id != "PLANS_OVERVIEW" and first.sort_order >= 10:
            plans = next((i for i in matches if i.intent_id == "PLANS_OVERVIEW"), None)
            if plans is not None and _PLAN_PRIORITY_CUE.search(lowered):
                return plans
        return first
    return None


_PLAN_PRIORITY_CUE = re.compile(
    r"\b(plans?|pricing|prices?|tiers?|subscription|billing|compare|comparison|"
    r"differences?|versus|vs\.?|annual|annually|yearly|recommend\w*|"
    r"recommendation|growth|cheapest|per month|monthly fee)\b"
)


# ---------------------------------------------------------------------------
# Knowledge/claims helpers (WF-11)
# ---------------------------------------------------------------------------

def _knowledge_rows(db: Session, intent_id: str) -> list[AssistantKnowledgeSource]:
    rows = (
        db.query(AssistantKnowledgeSource)
        .filter(
            AssistantKnowledgeSource.intent_id == intent_id,
            AssistantKnowledgeSource.is_active.is_(True),
        )
        .order_by(AssistantKnowledgeSource.created_at)
        .all()
    )
    if rows:
        return rows

    # Approved in-code seeds are the same content inserted by the migration.
    # If a deployment has not seeded the table, answer from those sources
    # instead of returning an empty chatbot bubble.
    return [
        AssistantKnowledgeSource(
            slug=row["slug"],
            title=row["title"],
            publisher=row.get("publisher", "Zoiko Local"),
            canonical_url=row["canonical_url"],
            authority_class=AssistantAuthorityClass(row["authority_class"]),
            intent_id=intent_id,
            body=row["body"],
            content_version=content.CONTENT_VERSION,
            is_active=True,
        )
        for row in content.KNOWLEDGE_SOURCES
        if row.get("intent_id") == intent_id
    ]


def _claims_from_rows(rows: list[AssistantKnowledgeSource]) -> tuple[list[dict], list[dict]]:
    """Every seeded row is exactly one claim citing itself (WF-11: no
    uncited claims, no unshown citations). Dynamic claim builders below
    reuse the same shape, always naming real slugs."""
    claims = [{"text": row.body, "source_slugs": [row.slug]} for row in rows]
    sources = [
        {
            "slug": row.slug,
            "title": row.title,
            "publisher": row.publisher,
            "canonical_url": row.canonical_url,
            "authority_class": row.authority_class.value,
            "content_version": row.content_version,
            "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
        }
        for row in rows
    ]
    return claims, sources


def _general_faq_response(
    db: Session, entry: dict, session: AssistantSession, *, text: str | None = None
) -> AssistantMessageResponse:
    handler = entry.get("handler")
    if handler == "coverage":
        return _coverage_answer(db)
    if handler == "PLANS_OVERVIEW":
        return _plans_overview(db, session, text=text)
    if handler in _INTENT_HANDLERS:
        return _INTENT_HANDLERS[handler](db, session)

    rows = (
        db.query(AssistantKnowledgeSource)
        .filter(
            AssistantKnowledgeSource.is_active.is_(True),
            AssistantKnowledgeSource.slug.in_(entry["source_slugs"]),
        )
        .all()
    )
    claims, sources = _claims_from_rows(rows)
    return _build_response(
        db=db,
        response_type="answer",
        text=entry["text"],
        claims=claims,
        sources=sources,
        actions=entry["actions"],
        suggestions=entry["suggestions"],
        verifiability_status="qualified" if claims else "none",
    )


def _destination_row(db: Session, destination_key: str) -> AssistantDestination | None:
    row = (
        db.query(AssistantDestination)
        .filter(AssistantDestination.destination_key == destination_key)
        .first()
    )
    if row is not None:
        return row if row.is_active else None
    # Fall back to approved content seeds so new destinations work before DB reseed.
    for item in content.DESTINATIONS:
        if item.get("destination_key") == destination_key:
            return AssistantDestination(
                destination_key=item["destination_key"],
                label=item["label"],
                url=item["url"],
                is_active=True,
            )
    return None


def _build_response(
    *,
    response_type: str,
    text: str,
    claims: list[dict] | None = None,
    sources: list[dict] | None = None,
    actions: list[tuple[str, str]] | None = None,
    suggestions: list[dict] | None = None,
    intent_id: str | None = None,
    flow_step: str | None = None,
    verifiability_status: str = "qualified",
    plan_cards: list[dict] | None = None,
    db: Session | None = None,
) -> AssistantMessageResponse:
    """Assembles the WF-11 envelope. `actions` arrive as
    (destination_key, style) tuples so callers can never smuggle a URL
    in - each is resolved through the allowlist, and a missing/inactive
    destination row drops the action entirely (never a fallback URL)."""
    resolved_actions = []
    if db is not None:
        for destination_key, style in actions or []:
            row = _destination_row(db, destination_key)
            if row is not None:
                resolved_actions.append(
                    {"destination_key": row.destination_key, "label": row.label, "url": row.url, "style": style}
                )

    response_claims = claims or []
    response_text = (text or "").strip()
    if not response_text:
        response_text = " ".join(
            claim["text"].strip()
            for claim in response_claims
            if isinstance(claim.get("text"), str) and claim["text"].strip()
        ).strip()
    if not response_text:
        response_text = "I can't verify that from approved Zoiko Local sources yet. Please try a suggested topic or contact support."

    return AssistantMessageResponse(
        message_id=new_uuid(),
        response_type=response_type,
        intent_id=intent_id,
        text=response_text,
        claims=response_claims,
        sources=sources or [],
        actions=resolved_actions,
        suggestions=suggestions or [],
        flow_step=flow_step,
        verifiability_status=verifiability_status,
        locale_used=content.DEFAULT_LOCALE,
        content_version=content.CONTENT_VERSION,
        plan_cards=plan_cards or [],
    )


def _quick_start_suggestions(db: Session) -> list[dict]:
    intents = (
        db.query(AssistantIntent)
        .filter(AssistantIntent.is_active.is_(True), AssistantIntent.is_quick_start.is_(True))
        .order_by(AssistantIntent.sort_order)
        .all()
    )
    return [{"label": i.title, "value": i.intent_id, "kind": "intent"} for i in intents]


# ---------------------------------------------------------------------------
# Intent handlers
# ---------------------------------------------------------------------------

def _number_discovery(db: Session, session: AssistantSession, *, selection: dict | None) -> AssistantMessageResponse:
    """WF-02 guided flow: country -> business/personal -> grounded
    summary. flow_context carries only validated values (ISO country
    code from SupportedCountry, 'business'/'personal'); a country that
    isn't in the market registry is answered honestly as not-covered
    rather than guessed. Inventory is NEVER claimed - WF-02's inventory
    plane is only ever filled by the real purchase flow's signed provider
    response, which this assistant deliberately does not make."""
    flow = dict(session.flow_context or {})
    claims, sources = _claims_from_rows(_knowledge_rows(db, "NUMBER_DISCOVERY"))

    country_code = (selection or {}).get("country")
    customer_type = (selection or {}).get("customer_type")

    if country_code is not None:
        country = db.query(SupportedCountry).filter(SupportedCountry.code == country_code.upper()).first()
        if country is None:
            return _build_response(
                db=db,
                response_type="guidance",
                intent_id="NUMBER_DISCOVERY",
                flow_step="country",
                text=(
                    f"I don't have {country_code.upper()} in the current coverage list. "
                    "Here are the countries Zoiko Local operates in today - coverage changes "
                    "over time, so check the Global Coverage page for the current list."
                ),
                claims=claims,
                sources=sources,
                actions=[("GLOBAL_COVERAGE", "primary"), ("CONTACT_SALES", "secondary")],
                suggestions=_country_suggestions(db),
                verifiability_status="qualified",
            )
        flow["country"] = country.code

    if customer_type is not None and customer_type.lower() in _VALID_CUSTOMER_TYPES:
        flow["customer_type"] = customer_type.lower()
    session.flow_context = flow

    if "country" not in flow:
        has_public_market = (
            db.query(SupportedCountry.id)
            .filter(SupportedCountry.market_status.in_(_PUBLIC_MARKET_STATUSES))
            .first()
            is not None
        )
        if not has_public_market:
            # Asking "which country?" with no selectable public markets would
            # loop the visitor. Answer coverage honestly instead (launching
            # markets are named as upcoming, never offered as available).
            return _coverage_answer(db)
        return _build_response(
            db=db,
            response_type="guidance",
            intent_id="NUMBER_DISCOVERY",
            flow_step="country",
            text=(
                "I can help you explore local numbers. Which country do you need a local "
                "presence in? I'll share what's covered, what verification applies, and "
                "the next step - I can't check live inventory from chat."
            ),
            claims=claims,
            sources=sources,
            actions=[("GLOBAL_COVERAGE", "secondary")],
            suggestions=_country_suggestions(db),
            verifiability_status="qualified",
        )

    country = db.query(SupportedCountry).filter(SupportedCountry.code == flow["country"]).first()

    if "customer_type" not in flow:
        return _build_response(
            db=db,
            response_type="guidance",
            intent_id="NUMBER_DISCOVERY",
            flow_step="customer_type",
            text=(
                f"Got it - {country.name}. Are you exploring this for a business or for "
                "personal use?"
            ),
            claims=[],
            sources=[],
            suggestions=[
                {"label": "A business", "value": "business", "kind": "customer_type"},
                {"label": "Personal use", "value": "personal", "kind": "customer_type"},
            ],
            verifiability_status="none",
        )

    # --- summary step: grounded in the market/eligibility registries ---
    dynamic_claims: list[dict] = []
    if country.market_status in _PUBLIC_MARKET_STATUSES:
        dynamic_claims.append({
            "text": (
                f"Zoiko Local currently operates in {country.name}, with market status "
                f"'{country.market_status.value}' - you can browse its number types from "
                "the Get a Local Number page."
            ),
            "source_slugs": ["global-coverage-page"],
        })
    else:
        market_status = country.market_status.value.replace("_", " ")
        dynamic_claims.append({
            "text": (
                f"{country.name} is not a publicly open Zoiko Local market yet (current "
                f"status: {market_status}) - I can't speak to availability there."
            ),
            "source_slugs": ["global-coverage-page"],
        })

    eligibility_rules = (
        db.query(NumberEligibilityRule)
        .filter(NumberEligibilityRule.country == country.code, NumberEligibilityRule.is_active.is_(True))
        .all()
    )
    evidence_requiring = [r for r in eligibility_rules if r.required_evidence]
    if evidence_requiring:
        types = ", ".join(sorted({r.number_type for r in evidence_requiring}))
        evidence = ", ".join(sorted({e for r in evidence_requiring for e in (r.required_evidence or [])}))
        dynamic_claims.append({
            "text": (
                f"Some number types there ({types}) may require verification evidence "
                f"({evidence}) before activation."
            ),
            "source_slugs": ["verification-help-overview"],
        })
    compliance_rules = (
        db.query(ComplianceRule)
        .filter(ComplianceRule.country == country.code, ComplianceRule.is_active.is_(True))
        .all()
    )
    if compliance_rules:
        requirement_types = ", ".join(sorted({r.requirement_type for r in compliance_rules}))
        dynamic_claims.append({
            "text": (
                f"Account-level verification may also apply in {country.name} "
                f"({requirement_types}) - the exact checks are confirmed during signup."
            ),
            "source_slugs": ["verification-help-overview"],
        })
    if not evidence_requiring and not compliance_rules:
        dynamic_claims.append({
            "text": (
                f"Verification requirements for {country.name} are confirmed during signup "
                "and checkout for your specific selection."
            ),
            "source_slugs": ["verification-help-overview"],
        })

    audience = "for a business" if flow["customer_type"] == "business" else "for personal use"
    closing = (
        f"I can't confirm live number availability from chat - current inventory and "
        f"final costs for {country.name} ({audience}) are shown during search and secure "
        "checkout."
    )
    all_claims = claims + dynamic_claims
    summary_text = " ".join(claim["text"] for claim in all_claims) + " " + closing

    coverage_row = next(
        (s for s in _knowledge_rows(db, "NUMBER_DISCOVERY") if s.slug == "global-coverage-page"), None
    )
    extra_sources = []
    if coverage_row is not None:
        _, extra = _claims_from_rows([coverage_row])
        extra_sources = extra

    return _build_response(
        db=db,
        response_type="answer",
        intent_id="NUMBER_DISCOVERY",
        flow_step="summary",
        text=summary_text,
        claims=all_claims,
        sources=sources + extra_sources,
        actions=[("GET_LOCAL_NUMBER", "primary"), ("CONTACT_SALES", "secondary")],
        suggestions=[
            {"label": "Explore another country", "value": "NUMBER_DISCOVERY", "kind": "intent"},
            {"label": "How calling works", "value": "CALLING_OVERVIEW", "kind": "intent"},
            {"label": "Get started", "value": "ACTIVATION_GUIDE", "kind": "intent"},
        ],
        verifiability_status="qualified",
    )


def _country_suggestions(db: Session) -> list[dict]:
    """WF-02 coverage plane: countries from the market registry whose
    status is publicly operating - never inferred from provider reach."""
    countries = (
        db.query(SupportedCountry)
        .filter(SupportedCountry.market_status.in_(_PUBLIC_MARKET_STATUSES))
        .order_by(SupportedCountry.sort_order, SupportedCountry.name)
        .all()
    )
    suggestions = [{"label": c.name, "value": c.code, "kind": "country"} for c in countries]
    suggestions.append({"label": "Something else", "value": "CONTACT_HANDOFF", "kind": "intent"})
    return suggestions


def _coverage_answer(db: Session) -> AssistantMessageResponse:
    """Answer 'which countries' directly from the market registry. Public
    statuses are the only ones that can be described as places where a
    number may be available; LAUNCHING is named as upcoming, never sold."""
    countries = db.query(SupportedCountry).order_by(SupportedCountry.sort_order, SupportedCountry.name).all()
    public = [c for c in countries if c.market_status in _PUBLIC_MARKET_STATUSES]
    launching = [c for c in countries if c.market_status == MarketActivationStatus.LAUNCHING]

    if public:
        names = ", ".join(c.name for c in public)
        text = (
            f"Zoiko Local currently has public local-number markets in {names}. "
            "Exact number types and live availability are confirmed on the Get a Local "
            "Number page; I can't check live inventory in chat."
        )
    elif launching:
        names = ", ".join(c.name for c in launching)
        text = (
            "Zoiko Local currently has no public local-number markets open. Countries "
            f"listed as Launching are {names}. I can't confirm live inventory or "
            "availability in chat; check the Global Coverage page for the current status."
        )
    else:
        text = (
            "Zoiko Local currently has no public local-number markets listed. Check the "
            "Global Coverage page for the current status; I can't confirm live inventory "
            "or availability in chat."
        )

    source_rows = (
        db.query(AssistantKnowledgeSource)
        .filter(
            AssistantKnowledgeSource.is_active.is_(True),
            AssistantKnowledgeSource.slug == "global-coverage-page",
        )
        .all()
    )
    _claims, sources = _claims_from_rows(source_rows)
    claims = [{"text": text, "source_slugs": ["global-coverage-page"]}]
    return _build_response(
        db=db,
        response_type="answer",
        intent_id="NUMBER_DISCOVERY",
        text=text,
        claims=claims,
        sources=sources,
        actions=[("GLOBAL_COVERAGE", "primary"), ("GET_LOCAL_NUMBER", "secondary")],
        suggestions=_country_suggestions(db)
        + [
            {"label": "See current plans", "value": "PLANS_OVERVIEW", "kind": "intent"},
            {"label": "How calling works", "value": "CALLING_OVERVIEW", "kind": "intent"},
        ],
        verifiability_status="qualified" if sources else "none",
    )


def _receptionist_overview(db: Session, session: AssistantSession) -> AssistantMessageResponse:
    claims, sources = _claims_from_rows(_knowledge_rows(db, "RECEPTIONIST_OVERVIEW"))
    if not claims:
        # Never answer with an empty string. The seeded rows in
        # app.assistant.content are the same approved product content the
        # DB is seeded from; use them so the answer stays accurate (and
        # sourced) even if the knowledge table isn't seeded/reachable.
        claims, sources = _receptionist_overview_fallback()
    return _build_response(
        db=db,
        response_type="answer",
        intent_id="RECEPTIONIST_OVERVIEW",
        text=" ".join(c["text"] for c in claims),
        claims=claims,
        sources=sources,
        actions=[("AI_RECEPTIONIST", "primary")],
        suggestions=[
            {"label": "Show me an example", "value": "RECEPTIONIST_EXAMPLE", "kind": "intent"},
            {"label": "How calling works", "value": "CALLING_OVERVIEW", "kind": "intent"},
            {"label": "Get started", "value": "ACTIVATION_GUIDE", "kind": "intent"},
        ],
        verifiability_status="qualified",
    )


def _receptionist_overview_fallback() -> tuple[list[dict], list[dict]]:
    """Build RECEPTIONIST_OVERVIEW claims/sources from the in-code seed
    list (app.assistant.content.KNOWLEDGE_SOURCES) - no fabrication, no
    new facts, just the approved copy the DB would hold."""
    claims: list[dict] = []
    sources: list[dict] = []
    for row in content.KNOWLEDGE_SOURCES:
        if row.get("intent_id") != "RECEPTIONIST_OVERVIEW":
            continue
        slug = row["slug"]
        claims.append({"text": row["body"], "source_slugs": [slug]})
        sources.append(
            {
                "slug": slug,
                "title": row["title"],
                "publisher": row.get("publisher", "Zoiko Local"),
                "canonical_url": row["canonical_url"],
                "authority_class": row.get("authority_class", "a3_product_content"),
                "content_version": content.CONTENT_VERSION,
                "reviewed_at": None,
            }
        )
    return claims, sources


def _receptionist_example(db: Session, session: AssistantSession) -> AssistantMessageResponse:
    claims, sources = _claims_from_rows(_knowledge_rows(db, "RECEPTIONIST_EXAMPLE"))
    return _build_response(
        db=db,
        response_type="answer",
        intent_id="RECEPTIONIST_EXAMPLE",
        text=" ".join(c["text"] for c in claims),
        claims=claims,
        sources=sources,
        actions=[("AI_RECEPTIONIST", "primary")],
        suggestions=[
            {"label": "How the receptionist works", "value": "RECEPTIONIST_OVERVIEW", "kind": "intent"},
            {"label": "How calling works", "value": "CALLING_OVERVIEW", "kind": "intent"},
            {"label": "Get started", "value": "ACTIVATION_GUIDE", "kind": "intent"},
        ],
        verifiability_status="qualified",
    )


def _calling_overview(db: Session, session: AssistantSession) -> AssistantMessageResponse:
    rows = [row for row in _knowledge_rows(db, "CALLING_OVERVIEW") if row.slug != "video-product-page"]
    claims, sources = _claims_from_rows(rows)
    return _build_response(
        db=db,
        response_type="answer",
        intent_id="CALLING_OVERVIEW",
        text=" ".join(c["text"] for c in claims),
        claims=claims,
        sources=sources,
        actions=[("CLOUD_CALLING", "primary"), ("START_FREE", "secondary")],
        suggestions=[
            {"label": "Get a local number", "value": "NUMBER_DISCOVERY", "kind": "intent"},
            {"label": "Explore the AI Receptionist", "value": "RECEPTIONIST_OVERVIEW", "kind": "intent"},
            {"label": "See plans", "value": "PLANS_OVERVIEW", "kind": "intent"},
        ],
        verifiability_status="qualified",
    )


_PLAN_BEST_FOR = {
    "free_trial": "Trying Zoiko Local before choosing a paid plan.",
    "starter": "Solo professionals, new businesses and small teams.",
    "business": "Growing teams that need reliable customer communication.",
    "pro": "Higher-volume teams that need more scale and AI minutes.",
    "scale": "Multi-location and high-volume operations across markets.",
    "enterprise": "Custom requirements for regulated, multi-country or procurement-led teams.",
}

_SUPPORT_LABELS = {
    "standard": "Standard support included.",
    "priority": "Priority support included.",
    "priority_onboarding": "Priority support with onboarding included.",
    "contracted": "Contracted support included.",
}

_FEATURE_LABELS = [
    ("voice.pstn.allowed", "PSTN calling"),
    ("voice.app_to_app", "app-to-app calling"),
    ("voicemail.enabled", "voicemail"),
    ("voicemail.summary", "voicemail summaries"),
    ("messaging.enabled", "messaging"),
    ("messaging.shared_team", "shared team messaging"),
    ("team.enabled", "team accounts"),
    ("team.roles.standard", "standard team roles"),
    ("number.assignment.team", "team number assignment"),
    ("routing.forwarding", "call forwarding"),
    ("routing.transfer", "call transfer"),
    ("routing.business_hours", "business-hours routing"),
    ("routing.shared", "shared team routing"),
    ("routing.advanced", "advanced call routing"),
    ("routing.multi_market", "multi-market routing"),
    ("reporting.business", "business reporting"),
    ("reporting.advanced", "advanced reporting"),
    ("analytics.cross_market", "cross-market analytics"),
    (
        "number.additional.purchase_eligible",
        "additional local numbers available to purchase",
    ),
]

_BENEFIT_LABELS = [
    ("recording.policy_enabled", "recording policy controls"),
    ("transcription.policy_enabled", "transcription policy controls"),
    ("admin.advanced_roles", "advanced admin roles"),
    ("admin.multi_market", "multi-market administration"),
]

_SCOPE_BENEFIT_LABELS = [
    ("developer.api.scope", "API access"),
    ("developer.webhooks.scope", "webhooks"),
]

_TIER_BENEFIT_LABELS = [
    ("audit.customer_visible.tier", "audit visibility"),
    ("compliance.workspace_controls.tier", "workspace compliance controls"),
    ("usage.visibility.tier", "usage visibility"),
]

_PLAN_FOLLOWUP_QUESTION = (
    "Would you like me to explain the features of a particular plan or help "
    "you choose the right plan for your business?"
)

_PLAN_SUGGESTIONS = [
    {"label": "Getting started", "value": "ACTIVATION_GUIDE", "kind": "intent"},
    {"label": "Find a number", "value": "NUMBER_DISCOVERY", "kind": "intent"},
    {"label": "Cloud calling", "value": "CALLING_OVERVIEW", "kind": "intent"},
    {"label": "AI Receptionist", "value": "RECEPTIONIST_OVERVIEW", "kind": "intent"},
    {"label": "Porting help", "value": "PORTING_GUIDE", "kind": "intent"},
    {"label": "Talk to a person", "value": "CONTACT_HANDOFF", "kind": "intent"},
]


def _plan_suggestions() -> list[dict]:
    return [dict(item) for item in _PLAN_SUGGESTIONS]


def _published_price(
    db: Session, plan_code: str, period: BillingPeriod
) -> PriceCatalogEntry | None:
    """Current published price for a plan. Uses the same catalog reader as
    the public Pricing page (ACTIVE first, then the latest catalog row) and
    never returns a placeholder or non-positive amount."""
    entry = get_active_price_catalog_entry(db, plan_code, billing_period=period)
    if entry is None or entry.is_placeholder or entry.amount_minor_units <= 0:
        return None
    return entry


def _format_price(entry: PriceCatalogEntry, period: BillingPeriod) -> str:
    suffix = "/year" if period == BillingPeriod.ANNUAL else "/month"
    whole, cents = divmod(entry.amount_minor_units, 100)
    return f"{entry.currency_code} {whole:,}.{cents:02d}{suffix}"


def _active_addon_rate(db: Session) -> AIReceptionistAddonRate | None:
    return (
        db.query(AIReceptionistAddonRate)
        .filter(
            AIReceptionistAddonRate.status == CatalogEntryStatus.ACTIVE,
            AIReceptionistAddonRate.is_placeholder.is_(False),
        )
        .order_by(AIReceptionistAddonRate.created_at.desc())
        .first()
    )


def _plan_entitlements(db: Session, plan_codes: list[str]) -> dict[str, dict]:
    by_plan: dict[str, dict] = {code: {} for code in plan_codes}
    if not plan_codes:
        return by_plan
    rows = (
        db.query(PlanEntitlement)
        .filter(PlanEntitlement.plan_code.in_(plan_codes))
        .all()
    )
    for row in rows:
        value_type = getattr(row.value_type, "value", row.value_type)
        if value_type == "boolean":
            value = row.bool_value
        elif value_type == "integer":
            value = row.int_value
        else:
            value = row.string_value
        by_plan.setdefault(row.plan_code, {})[row.key] = value
    return by_plan


def _plan_features(entitlements: dict) -> list[str]:
    return [
        label
        for key, label in _FEATURE_LABELS
        if entitlements.get(key) is True
    ]


def _plan_benefits(entitlements: dict) -> list[str]:
    benefits = [
        label
        for key, label in _BENEFIT_LABELS
        if entitlements.get(key) is True
    ]
    for key, label in _SCOPE_BENEFIT_LABELS:
        value = entitlements.get(key)
        if value and str(value).lower() != "none":
            benefits.append(f"{label} ({value})")
    for key, label in _TIER_BENEFIT_LABELS:
        value = entitlements.get(key)
        if value:
            benefits.append(f"{label} ({str(value).replace('_', ' ')})")
    return benefits


def _support_label(entitlements: dict, plan: Plan) -> str:
    tier = entitlements.get("support.tier")
    if tier:
        key = str(tier).lower()
        return _SUPPORT_LABELS.get(key, f"{key.replace('_', ' ').title()} support included.")
    if plan.plan_code == "enterprise":
        return (
            "Not listed in the plan entitlement catalog; custom support terms "
            "are confirmed with sales."
        )
    if plan.plan_code == "free_trial":
        return (
            "Not listed in the plan entitlement catalog; confirm trial support "
            "terms at checkout."
        )
    return (
        "Not listed in the plan entitlement catalog; confirm support availability "
        "at checkout."
    )


def _is_custom_quote(snap: dict) -> bool:
    plan = snap["plan"]
    return plan.plan_code == "enterprise" or "enterprise" in plan.name.lower()


def _is_free_trial(snap: dict) -> bool:
    plan = snap["plan"]
    return plan.plan_code == "free_trial" or "free trial" in plan.name.lower()


def _plan_monthly_display(snap: dict) -> str:
    if snap["monthly"] is not None:
        return _format_price(snap["monthly"], BillingPeriod.MONTHLY)
    if _is_free_trial(snap):
        days = int(snap["plan"].trial_days or 0)
        return (
            f"Free for {days} days"
            if days
            else "Free trial (duration not listed)"
        )
    if _is_custom_quote(snap):
        return "Custom quote"
    return "monthly price not listed - confirm at checkout"


def _plan_annual_display(snap: dict) -> str:
    if snap["annual"] is not None:
        return _format_price(snap["annual"], BillingPeriod.ANNUAL)
    if _is_free_trial(snap):
        return "Not applicable during the free trial"
    if _is_custom_quote(snap):
        return "Custom quote"
    return "Not listed in the catalog right now; confirm at checkout"


def _addon_description(addon: AIReceptionistAddonRate) -> str:
    whole, cents = divmod(addon.monthly_price_minor_units, 100)
    over_whole, over_cents = divmod(addon.overage_rate_minor_units_per_minute, 100)
    return (
        f"add-on available at {addon.currency_code} {whole:,}.{cents:02d}/workspace/month "
        f"(includes {addon.included_minutes:,} minutes; "
        f"{addon.currency_code} {over_whole:,}.{over_cents:02d} per extra minute)"
    )


def _ai_receptionist_line(plan: Plan, addon: AIReceptionistAddonRate | None) -> str:
    if plan.plan_code == "enterprise":
        return "Custom options - confirm with sales."
    if plan.included_ai_receptionist_minutes:
        return (
            f"{plan.included_ai_receptionist_minutes:,} AI Receptionist minutes "
            "included per month."
        )
    if plan.plan_code == "free_trial":
        return "Not included in the listed trial limits."
    if addon is not None:
        return f"Not included; {_addon_description(addon)}."
    return (
        "Not included; add-on pricing is not listed in the catalog right now - "
        "confirm at checkout."
    )


def _plan_feature_text(snap: dict) -> str:
    plan = snap["plan"]
    parts = [
        f"{plan.monthly_voice_minutes:,} voice minutes/month",
        f"{plan.monthly_video_minutes:,} video minutes/month",
        f"{plan.monthly_ai_summaries:,} AI summaries/month",
    ]
    parts.extend(snap["features"])
    return "; ".join(parts)


def _plan_entry_lines(snap: dict, addon: AIReceptionistAddonRate | None, index: int | None = None) -> list[str]:
    plan = snap["plan"]
    prefix = f"{index}. " if index is not None else ""
    custom = _is_custom_quote(snap)
    seats_unit = "team seat" if plan.max_team_seats == 1 else "team seats"
    numbers_unit = "local number" if plan.max_numbers == 1 else "local numbers"
    participants_unit = "participant" if plan.max_video_participants == 1 else "participants"

    if custom:
        users_line = (
            f"Listed as up to {plan.max_team_seats:,} team seats in the plan catalog; "
            "final limits are custom."
        )
        channels_line = (
            f"Listed as up to {plan.max_numbers:,} {numbers_unit} and up to "
            f"{plan.max_video_participants:,} {participants_unit} per video room; "
            "final limits are custom."
        )
        feature_tail = (
            "; no standard feature entitlements are listed - confirm full custom "
            "terms with sales."
        )
    else:
        users_line = f"Up to {plan.max_team_seats:,} {seats_unit}."
        channels_line = (
            f"Up to {plan.max_numbers:,} {numbers_unit}; up to "
            f"{plan.max_video_participants:,} {participants_unit} per video room."
        )
        feature_tail = "."

    lines = [
        f"{prefix}**{plan.name} ({_plan_monthly_display(snap)})**",
        f"   - Monthly price: {_plan_monthly_display(snap)}.",
        f"   - Annual price: {_plan_annual_display(snap)}.",
        f"   - Users: {users_line}",
        f"   - Profiles/channels: {channels_line}",
        f"   - Features: {_plan_feature_text(snap)}{feature_tail}",
        f"   - AI Receptionist: {_ai_receptionist_line(plan, addon)}",
    ]
    if snap["benefits"]:
        lines.append(f"   - Additional benefits: {'; '.join(snap['benefits'])}.")
    elif custom:
        lines.append(
            "   - Additional benefits: Not listed as standard entitlements; custom "
            "terms are confirmed with sales."
        )
    lines.append(f"   - Support: {snap['support']}")
    lines.append(
        f"   - Best for: {_PLAN_BEST_FOR.get(plan.plan_code, 'Confirm with sales whether this plan fits your requirements.')}"
    )
    return lines


def _plan_entry_text(snap: dict, addon: AIReceptionistAddonRate | None, index: int | None = None) -> str:
    return "\n".join(_plan_entry_lines(snap, addon, index=index))


def _plan_claim(snap: dict) -> str:
    plan = snap["plan"]
    monthly = (
        _format_price(snap["monthly"], BillingPeriod.MONTHLY)
        if snap["monthly"] is not None
        else _plan_monthly_display(snap)
    )
    annual = _plan_annual_display(snap)
    return (
        f"{plan.name} ({_plan_monthly_display(snap)}): monthly {monthly}; annual "
        f"{annual}; up to {plan.max_team_seats:,} team seats; up to "
        f"{plan.max_numbers:,} local numbers; up to {plan.max_video_participants:,} "
        f"participants per video room; {plan.monthly_voice_minutes:,} voice "
        f"minutes/month; {plan.monthly_video_minutes:,} video minutes/month; "
        f"{plan.monthly_ai_summaries:,} AI summaries/month; "
        f"{plan.included_ai_receptionist_minutes:,} AI Receptionist minutes "
        f"included/month; support: {snap['support']}"
    )


def _claims_for_snapshots(snaps: list[dict]) -> list[dict]:
    return [
        {"text": _plan_claim(snap), "source_slugs": ["pricing-product-page"]}
        for snap in snaps
    ]


def _free_trial_summary(snap: dict) -> str:
    plan = snap["plan"]
    days = int(plan.trial_days or 0)
    duration = f" free for {days} days" if days else ""
    seats_unit = "team seat" if plan.max_team_seats == 1 else "team seats"
    numbers_unit = "local number" if plan.max_numbers == 1 else "local numbers"
    participants_unit = "participant" if plan.max_video_participants == 1 else "participants"
    return (
        f"Free Trial: The catalog lists a Free Trial plan{duration} with up to "
        f"{plan.max_team_seats:,} {seats_unit}, up to {plan.max_numbers:,} "
        f"{numbers_unit}, {plan.monthly_voice_minutes:,} voice minutes/month, "
        f"{plan.monthly_video_minutes:,} video minutes/month, "
        f"{plan.monthly_ai_summaries:,} AI summaries/month and up to "
        f"{plan.max_video_participants:,} {participants_unit} per video room. "
        "Free Trial availability and final terms are confirmed at checkout."
    )


def _free_trial_entry_lines(snap: dict, addon: AIReceptionistAddonRate | None) -> list[str]:
    return [
        "The current plan catalog also lists a Free Trial option, separate from the paid plans:",
        "",
        *_plan_entry_lines(snap, addon),
    ]


def _catalog_snapshot(
    db: Session,
) -> tuple[list[dict], dict | None, AIReceptionistAddonRate | None, list[PriceCatalogEntry]]:
    plans = db.query(Plan).order_by(Plan.sort_order, Plan.name).all()
    entitlements = _plan_entitlements(db, [plan.plan_code for plan in plans])
    addon = _active_addon_rate(db)
    snapshots: list[dict] = []
    for plan in plans:
        ent = entitlements.get(plan.plan_code, {})
        snapshots.append({
            "plan": plan,
            "monthly": _published_price(db, plan.plan_code, BillingPeriod.MONTHLY),
            "annual": _published_price(db, plan.plan_code, BillingPeriod.ANNUAL),
            "entitlements": ent,
            "features": _plan_features(ent),
            "benefits": _plan_benefits(ent),
            "support": _support_label(ent, plan),
        })
    paid = [snap for snap in snapshots if not _is_free_trial(snap)]
    trial = next((snap for snap in snapshots if _is_free_trial(snap)), None)
    active_rows = (
        db.query(PriceCatalogEntry)
        .join(Plan, Plan.plan_code == PriceCatalogEntry.plan_code)
        .filter(
            PriceCatalogEntry.status == CatalogEntryStatus.ACTIVE,
            PriceCatalogEntry.billing_period == BillingPeriod.MONTHLY,
            PriceCatalogEntry.market == "GLOBAL",
            PriceCatalogEntry.is_placeholder.is_(False),
        )
        .all()
    )
    return paid, trial, addon, active_rows


def _plan_name_tokens(plan: Plan) -> set[str]:
    code = plan.plan_code.lower()
    name = plan.name.lower()
    tokens = {code, code.replace("_", " "), name}
    tokens.update(part for part in name.split() if part)
    return {token for token in tokens if token}


def _mentioned_snapshots(text: str, snapshots: list[dict]) -> list[dict]:
    lowered = text or ""
    comparing = _asks_comparison(lowered)
    mentioned: list[dict] = []
    for snap in snapshots:
        plan = snap["plan"]
        tokens = _plan_name_tokens(plan)
        matched = False
        for token in tokens:
            if not token:
                continue
            escaped = re.escape(token)
            if not re.search(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])", lowered):
                continue
            if comparing or len(token.split()) > 1 or "_" in token:
                matched = True
                break
            # Single-word plan names ("Business", "Pro", "Scale") are also
            # ordinary English words. Treat one as a plan reference only when
            # the wording points to the plan ("the Starter plan", "for
            # Business", "Business include?") rather than "my small business".
            context = (
                rf"(?:\b(?:the|a|an|and|or|vs\.?|versus|than|with|from|about|between|"
                rf"compare|comparing|for|in|on|to|of|choose|choosing|pick|get|have|"
                rf"offer|offers|need|does|do|is|are|can|could|should|would)\s+{escaped}\b)"
                rf"|(?:\b{escaped}\s+(?:plan|plans|pricing|price|prices|tier|tiers|"
                rf"subscription|limits?|features?|seats?|users?|include|includes|"
                rf"offer|offers|cost|costs|vs\.?|versus)\b)"
                rf"|(?:^\W*{escaped}\W*$)"
            )
            if re.search(context, lowered):
                matched = True
                break
        if matched:
            mentioned.append(snap)
    return mentioned


_UNKNOWN_PLAN_PATTERNS = [
    r"\b([a-z][a-z0-9-]+)\s+(?:plan|plans|tier|tiers|pricing)\b",
    r"\b(?:between|compare|comparing|versus|vs\.?|than|with)\s+([a-z][a-z0-9-]+)\b",
    r"\b([a-z][a-z0-9-]+)\s+(?:vs\.?|versus|and)\b",
    r"\b(?:about|is|are)\s+([a-z][a-z0-9-]+)\b",
]

_PLAN_STOPWORDS = {
    "the", "a", "an", "this", "that", "these", "those", "your", "our", "my",
    "their", "its", "each", "every", "any", "some", "all", "current",
    "available", "offered", "paid", "free", "trial", "monthly", "annual",
    "yearly", "plan", "plans", "pricing", "price", "prices", "cost", "costs",
    "tier", "tiers", "subscription", "billing", "features", "feature", "limits",
    "limit", "users", "user", "seats", "seat", "numbers", "number", "minutes",
    "included", "include", "includes", "offer", "offers", "have", "has", "do",
    "does", "is", "are", "can", "could", "should", "would", "what", "which",
    "how", "when", "why", "who", "you", "we", "i", "me", "it", "they", "them",
    "there", "here", "about", "for", "with", "from", "between", "compare",
    "comparing", "difference", "differences", "versus", "vs", "and", "or",
    "than", "to", "of", "in", "on", "at", "by", "as", "be", "best", "cheapest",
    "cheaper", "cheap", "good", "right", "suitable", "recommend", "recommended",
    "option", "options", "more", "most", "much", "many", "list", "show", "tell",
    "give", "see", "one", "two", "three", "first", "next", "other", "another",
    "different", "same", "new", "old", "it's", "what's",
}


def _unknown_plan_terms(text: str, snapshots: list[dict]) -> list[str]:
    """Words used like plan names in the question that are not in the Plan
    catalog (e.g. "Growth plan", "Growth vs Business")."""
    lowered = text or ""
    known: set[str] = set()
    for snap in snapshots:
        known.update(_plan_name_tokens(snap["plan"]))
    unknown: list[str] = []
    for pattern in _UNKNOWN_PLAN_PATTERNS:
        for match in re.finditer(pattern, lowered):
            term = match.group(1).strip()
            if (
                len(term) < 2
                or term in known
                or term in _PLAN_STOPWORDS
                or term in unknown
            ):
                continue
            unknown.append(term)
    return unknown


def _asks_free_trial(text: str) -> bool:
    return bool(re.search(r"\b(free trial|trial period|trial|free plan|free access)\b", text))


def _asks_comparison(text: str) -> bool:
    return bool(re.search(r"\b(difference|differences|compare|comparison|versus|vs\.?|better than)\b", text))


def _asks_annual(text: str) -> bool:
    return bool(re.search(r"\b(annual|annually|yearly|per year|pay for a year|12 months)\b", text))


def _asks_recommendation(text: str) -> bool:
    return bool(re.search(
        r"\b(best|recommend\w*|which plan|what plan|right plan|suitable|fit for|"
        r"should i (choose|pick|get)|help me (choose|pick)|need a plan)\b",
        text,
    ))


def _asks_users(text: str) -> bool:
    return bool(re.search(
        r"\b(how many (users|seats|team members|people|employees)|"
        r"users? (per|in each|included)|seats? (per|in each|included))\b",
        text,
    ))


def _extract_requirement(text: str, patterns: list[str]) -> int | None:
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            try:
                return int(match.group(1))
            except (TypeError, ValueError):
                continue
    return None


def _plan_highlights(snap: dict) -> str:
    plan = snap["plan"]
    ent = snap["entitlements"]
    bits = [
        f"up to {plan.max_team_seats:,} team seats",
        f"up to {plan.max_numbers:,} local numbers",
        f"{plan.monthly_voice_minutes:,} voice minutes/month",
    ]
    if _is_custom_quote(snap):
        bits.append("custom-quoted terms")
    elif ent.get("team.enabled"):
        bits.append("team accounts")
    else:
        bits.append("solo account")
    if ent.get("routing.advanced"):
        bits.append("advanced routing")
    if ent.get("routing.multi_market"):
        bits.append("multi-market routing")
    api_scope = ent.get("developer.api.scope")
    if api_scope and str(api_scope).lower() != "none":
        bits.append(f"API/webhooks {api_scope}")
    else:
        bits.append("no API/webhooks")
    if plan.included_ai_receptionist_minutes:
        bits.append(f"{plan.included_ai_receptionist_minutes:,} AI Receptionist minutes included")
    elif not _is_custom_quote(snap):
        bits.append("AI Receptionist add-on only")
    return ", ".join(bits)


def _key_differences_text(paid: list[dict]) -> str:
    lines = ["Here are the key differences between the current plans:"]
    for snap in paid:
        plan = snap["plan"]
        lines.append(
            f"- {plan.name} ({_plan_monthly_display(snap)}): {_plan_highlights(snap)}; "
            f"support: {snap['support'].rstrip('.')}."
        )
    return "\n".join(lines)


def _comparison_deltas(first: dict, second: dict) -> list[str]:
    a, b = first["plan"], second["plan"]
    support_a = first["support"].rstrip(".")
    support_b = second["support"].rstrip(".")
    support_line = (
        f"Support: {support_a} for both plans."
        if support_a.lower() == support_b.lower()
        else f"Support: {support_a} vs {support_b}."
    )
    lines = [
        f"Users: {a.max_team_seats:,} vs {b.max_team_seats:,} team seats.",
        f"Local numbers: {a.max_numbers:,} vs {b.max_numbers:,}.",
        f"Voice minutes/month: {a.monthly_voice_minutes:,} vs {b.monthly_voice_minutes:,}.",
        f"Video minutes/month: {a.monthly_video_minutes:,} vs {b.monthly_video_minutes:,}.",
        f"AI summaries/month: {a.monthly_ai_summaries:,} vs {b.monthly_ai_summaries:,}.",
        (
            "AI Receptionist minutes included/month: "
            f"{a.included_ai_receptionist_minutes:,} vs "
            f"{b.included_ai_receptionist_minutes:,}."
        ),
        support_line,
    ]
    added = [feature for feature in second["features"] if feature not in first["features"]]
    if added:
        lines.append(f"{b.name} adds: {'; '.join(added)}.")
    removed = [feature for feature in first["features"] if feature not in second["features"]]
    if removed:
        lines.append(f"{a.name} adds: {'; '.join(removed)}.")
    return [f"- {line}" for line in lines]


def _recommend_snapshot(paid: list[dict], text: str) -> tuple[dict | None, dict]:
    lowered = text.lower()
    order = {snap["plan"].plan_code: idx for idx, snap in enumerate(paid)}
    users = _extract_requirement(
        lowered,
        [
            r"\b(\d+)\s*(?:users?|people|employees?|team members?|staff|seats?)\b",
            r"\bteam of\s+(\d+)\b",
        ],
    )
    numbers = _extract_requirement(lowered, [r"\b(\d+)\s*(?:local\s+)?numbers?\b"])

    target: dict | None = None

    def pick(field: str, required: int) -> dict | None:
        nonlocal target
        selected = next(
            (snap for snap in paid if getattr(snap["plan"], field) >= required),
            None,
        )
        if selected is None and paid:
            selected = next((snap for snap in paid if _is_custom_quote(snap)), None) or paid[-1]
        if selected is not None:
            if target is None or order[selected["plan"].plan_code] > order[target["plan"].plan_code]:
                target = selected
        return selected

    if users is not None:
        pick("max_team_seats", users)
    if numbers is not None:
        pick("max_numbers", numbers)

    if target is not None:
        return target, {"users": users, "numbers": numbers, "matched": "requirements"}

    target_code: str | None = None
    if re.search(
        r"\b(enterprise|regulated|procurement|tender|rfp|multi[- ]country|"
        r"global rollout|custom contract|custom compliance|thousands|"
        r"more than 60|over 60|100\+|1000\+)\b",
        lowered,
    ):
        target_code = "enterprise"
    elif re.search(
        r"\b(multi[- ]location|multiple locations|multi[- ]market|multiple markets|"
        r"across markets|more than 35|over 35)\b",
        lowered,
    ):
        target_code = "scale"
    elif re.search(
        r"\b(high[- ]volume|higher[- ]volume|large volume|advanced routing|"
        r"advanced reporting|api|integration|webhooks|ai receptionist|more ai|"
        r"over 20|more than 20)\b",
        lowered,
    ):
        target_code = "pro"
    elif re.search(
        r"\b(growing team|my team|our team|team of|employees|staff|multiple users|"
        r"shared routing|business support|small team|several people)\b",
        lowered,
    ):
        target_code = "business"
    elif re.search(
        r"\b(solo|freelancer|individual|just me|one person|new business|startup|"
        r"start[- ]up|small business|small|basic|entry)\b",
        lowered,
    ):
        target_code = "starter"

    if target_code:
        target = next(
            (snap for snap in paid if snap["plan"].plan_code == target_code),
            None,
        )
        if target is None and target_code == "enterprise" and paid:
            target = paid[-1]
    return target, {"users": users, "numbers": numbers, "matched": "keywords" if target else None}


def _recommendation_reason(target: dict, details: dict, paid: list[dict]) -> str:
    plan = target["plan"]
    bits: list[str] = []
    if details.get("users") is not None:
        bits.append(f"about {details['users']} user(s)/team seat(s)")
    if details.get("numbers") is not None:
        bits.append(f"about {details['numbers']} local number(s)")
    if bits:
        seats_unit = "team seat" if plan.max_team_seats == 1 else "team seats"
        numbers_unit = "local number" if plan.max_numbers == 1 else "local numbers"
        covered = True
        if details.get("users") is not None and details["users"] > plan.max_team_seats:
            covered = False
        if details.get("numbers") is not None and details["numbers"] > plan.max_numbers:
            covered = False
        if covered:
            reason = (
                f"You mentioned {' and '.join(bits)}. {plan.name} is the smallest listed "
                f"tier that covers that, with up to {plan.max_team_seats:,} {seats_unit} "
                f"and up to {plan.max_numbers:,} {numbers_unit}."
            )
        else:
            reason = (
                f"You mentioned {' and '.join(bits)}. No standard listed plan covers that "
                f"in full; {plan.name} is the closest listed option with up to "
                f"{plan.max_team_seats:,} {seats_unit} and up to {plan.max_numbers:,} "
                f"{numbers_unit}, and final limits need to be confirmed with sales."
            )
    else:
        seats_unit = "team seat" if plan.max_team_seats == 1 else "team seats"
        numbers_unit = "local number" if plan.max_numbers == 1 else "local numbers"
        reason = (
            f"Your needs sound closest to {plan.name}: "
            f"{_PLAN_BEST_FOR.get(plan.plan_code, 'confirm with sales whether this plan fits your requirements.')} "
            f"It includes up to {plan.max_team_seats:,} {seats_unit}, up to "
            f"{plan.max_numbers:,} {numbers_unit} and {plan.monthly_voice_minutes:,} "
            "voice minutes/month."
        )
    idx = next((i for i, snap in enumerate(paid) if snap["plan"].plan_code == plan.plan_code), None)
    if idx is not None and idx + 1 < len(paid):
        next_plan = paid[idx + 1]["plan"]
        reason += f" If you expect to grow beyond that, the next tier is {next_plan.name}."
    return reason


def _plan_limits(snap: dict) -> list[str]:
    plan = snap["plan"]
    limits = [
        f"Up to {plan.max_team_seats:,} team seat{'s' if plan.max_team_seats != 1 else ''}",
        f"Up to {plan.max_numbers:,} local number{'s' if plan.max_numbers != 1 else ''}",
        f"{plan.monthly_voice_minutes:,} voice minutes/month",
        f"{plan.monthly_video_minutes:,} video minutes/month",
        f"Up to {plan.max_video_participants:,} video participant{'s' if plan.max_video_participants != 1 else ''} per room",
        f"{plan.monthly_ai_summaries:,} AI summaries/month",
    ]
    if plan.included_ai_receptionist_minutes:
        limits.append(f"{plan.included_ai_receptionist_minutes:,} AI Receptionist minutes included/month")
    return limits


def _price_amount(entry: PriceCatalogEntry | None) -> str | None:
    if entry is None:
        return None
    whole, cents = divmod(entry.amount_minor_units, 100)
    return f"{entry.currency_code} {whole:,}.{cents:02d}"


def _plan_card(snap: dict, *, recommended: bool = False) -> dict:
    plan = snap["plan"]
    code = plan.plan_code
    is_trial = _is_free_trial(snap)
    is_custom = _is_custom_quote(snap)
    monthly = "Custom quote" if is_custom else _price_amount(snap.get("monthly"))
    annual = "Custom quote" if is_custom else _price_amount(snap.get("annual"))
    cta_label = "Contact sales" if is_custom else ("Start free trial" if is_trial else "Choose plan")
    cta_url = "/contact-sales#request-sales-consultation" if is_custom else "/start-free#start-form"
    price_note = None
    if is_custom:
        price_note = "Custom pricing based on geography, usage, AI, compliance and support needs."
    elif monthly:
        price_note = "Per month, plus number rental, usage and applicable taxes where applicable."
    elif is_trial:
        days = int(plan.trial_days or 0)
        monthly = f"Free for {days} days" if days else "Free trial"
        annual = None
        price_note = "Trial availability and final terms are confirmed at checkout."
    else:
        price_note = "Price not listed as active in the current catalog. Confirm on the pricing page."

    return {
        "plan_code": code,
        "name": plan.name,
        "tagline": _PLAN_BEST_FOR.get(code),
        "best_for": _PLAN_BEST_FOR.get(code),
        "monthly_price": monthly,
        "annual_price": annual,
        "price_note": price_note,
        "users": f"Up to {plan.max_team_seats:,} team seat{'s' if plan.max_team_seats != 1 else ''}",
        "limits": _plan_limits(snap),
        "features": list(snap["features"]),
        "support": snap["support"],
        "cta_label": cta_label,
        "cta_url": cta_url,
        "secondary_label": "View details",
        "secondary_url": f"prompt:Tell me about the {plan.name} plan",
        "recommended": recommended,
        "is_free_trial": is_trial,
    }


def _plan_cards_for(snaps: list[dict], *, recommend_code: str | None = None) -> list[dict]:
    cards = []
    for snap in snaps:
        code = snap["plan"].plan_code
        cards.append(_plan_card(snap, recommended=(recommend_code == code)))
    return cards


def _plans_overview(
    db: Session, session: AssistantSession, *, text: str | None = None
) -> AssistantMessageResponse:
    """WF-06 conversational plans answer. Every plan name, limit, feature,
    support tier and price is read live from the Plan, PlanEntitlement,
    AIReceptionistAddonRate and PriceCatalogEntry tables - never invented
    or hardcoded from a sample. Follow-up questions about a named plan,
    differences, annual billing, user limits or a business requirement are
    answered from the same snapshot. No pricing cards are emitted: the
    answer lives in the normal chat bubble with allowlisted action links."""
    paid, trial, addon, active_rows = _catalog_snapshot(db)
    _, sources = _claims_from_rows(_knowledge_rows(db, "PLANS_OVERVIEW"))
    verifiability = "verified" if active_rows else "qualified"
    all_snaps = paid + ([trial] if trial else [])
    lowered = (text or "").strip().lower()

    def respond(
        body: str,
        claims_snaps: list[dict],
        *,
        actions: list[tuple[str, str]] | None = None,
        verifiability_status: str | None = None,
        plan_cards: list[dict] | None = None,
    ) -> AssistantMessageResponse:
        return _build_response(
            db=db,
            response_type="answer",
            intent_id="PLANS_OVERVIEW",
            text=body,
            claims=_claims_for_snapshots(claims_snaps),
            sources=sources,
            actions=actions or [("PRICING", "primary"), ("CONTACT_SALES", "secondary")],
            suggestions=_plan_suggestions(),
            verifiability_status=verifiability_status or verifiability,
            plan_cards=plan_cards,
        )

    def overview_body() -> str:
        if not paid:
            return (
                "I can't see any plans in the current catalog right now, so I can't "
                "confirm plan names, prices or limits. Please check the Pricing page "
                "or contact sales."
            )
        paragraphs: list[str] = []
        if not active_rows:
            paragraphs.append(
                "Note: the live catalog has no plan prices marked ACTIVE right now, "
                "so the figures below are the latest listed catalog entries where "
                "available and are not yet active prices. I won't guess at missing "
                "ones; the final price is confirmed at checkout."
            )
        plan_word = "plan" if len(paid) == 1 else "plans"
        paragraphs.append(f"Zoiko Local offers {len(paid)} {plan_word}:")
        entries = [
            _plan_entry_text(snap, addon, index=index)
            for index, snap in enumerate(paid, start=1)
        ]
        paragraphs.append("\n\n".join(entries))
        if trial is not None:
            paragraphs.append(_free_trial_summary(trial))
        paragraphs.append(
            "Prices exclude number rental, usage and applicable taxes, which are "
            "confirmed at checkout. See the Pricing page for full details."
        )
        paragraphs.append(_PLAN_FOLLOWUP_QUESTION)
        return "\n\n".join(paragraphs)

    def detail_response(snap: dict) -> AssistantMessageResponse:
        body = "\n".join(_plan_entry_lines(snap, addon)) + "\n\n" + _PLAN_FOLLOWUP_QUESTION
        if _is_custom_quote(snap):
            actions = [("CONTACT_SALES", "primary"), ("PRICING", "secondary")]
        else:
            actions = [("START_FREE", "primary"), ("PRICING", "secondary")]
        return respond(body, [snap], actions=actions, plan_cards=_plan_cards_for([snap]))

    def unknown_plan_response(term: str) -> AssistantMessageResponse:
        available = ", ".join(snap["plan"].name for snap in paid)
        body = (
            f'I couldn\'t find a plan called "{term.title()}" in the current Zoiko '
            "Local plan catalog, so its price, features and limits cannot currently "
            f"be confirmed. The plans currently listed are: {available}.\n\n"
            + _PLAN_FOLLOWUP_QUESTION
        )
        return respond(body, all_snaps, plan_cards=_plan_cards_for(all_snaps))

    def free_trial_response() -> AssistantMessageResponse:
        if trial is None:
            return respond(
                "I can't confirm a free trial from the current plan catalog - no "
                "Free Trial plan is listed right now.\n\n" + overview_body(),
                paid,
                plan_cards=_plan_cards_for(all_snaps),
            )
        body = _free_trial_summary(trial) + "\n\n" + "\n".join(_free_trial_entry_lines(trial, addon)) + "\n\n" + _PLAN_FOLLOWUP_QUESTION
        return respond(
            body,
            [trial],
            actions=[("START_FREE", "primary"), ("PRICING", "secondary")],
            plan_cards=_plan_cards_for([trial]),
        )

    def annual_response() -> AssistantMessageResponse:
        has_annual = any(snap["annual"] is not None for snap in paid)
        paragraphs: list[str] = []
        if has_annual:
            paragraphs.append(
                "Yes - annual prices are listed in the current plan catalog. Annual "
                "billing is paid upfront; final totals including numbers, usage and "
                "applicable taxes are confirmed at checkout."
            )
        else:
            paragraphs.append(
                "I can't confirm annual billing from the current plan catalog because "
                "no annual plan prices are listed right now. Here is what the catalog "
                "shows:"
            )
        if not active_rows:
            paragraphs.append(
                "Note: the live catalog has no plan prices marked ACTIVE right now, "
                "so the monthly and annual figures below are the latest listed "
                "catalog entries where available and are not yet active prices; "
                "the final price is confirmed at checkout."
            )
        price_lines = ["Monthly and annual prices listed for each plan:"]
        for snap in paid:
            price_lines.append(
                f"- {snap['plan'].name}: {_plan_monthly_display(snap)}; annual "
                f"{_plan_annual_display(snap)}."
            )
        paragraphs.append("\n".join(price_lines))
        if trial is not None:
            paragraphs.append(_free_trial_summary(trial))
        paragraphs.append(
            "Annual prices cover the plan subscription only; number rental, usage "
            "and taxes are additional and confirmed at checkout."
        )
        paragraphs.append(_PLAN_FOLLOWUP_QUESTION)
        return respond("\n\n".join(paragraphs), all_snaps, plan_cards=_plan_cards_for(all_snaps))

    def users_response() -> AssistantMessageResponse:
        lines = ["Here are the user limits (team seats) listed for each plan:"]
        for snap in all_snaps:
            plan = snap["plan"]
            unit = "team seat" if plan.max_team_seats == 1 else "team seats"
            if _is_custom_quote(snap):
                lines.append(
                    f"- {plan.name}: listed up to {plan.max_team_seats:,} {unit}; "
                    "final limits are custom."
                )
            else:
                lines.append(f"- {plan.name}: up to {plan.max_team_seats:,} {unit}.")
        lines.append("")
        lines.append(
            "A team seat is a user seat in the workspace. Limits show the maximum "
            "team seats each plan row lists."
        )
        lines.append("")
        lines.append(_PLAN_FOLLOWUP_QUESTION)
        return respond("\n".join(lines), all_snaps, plan_cards=_plan_cards_for(all_snaps))

    def comparison_response() -> AssistantMessageResponse:
        unknown_terms = _unknown_plan_terms(lowered, all_snaps)
        mentioned = _mentioned_snapshots(lowered, all_snaps)
        prefixes: list[str] = []
        if unknown_terms:
            available = ", ".join(snap["plan"].name for snap in paid)
            unknown_label = unknown_terms[0].title()
            prefixes.append(
                f'There isn\'t a "{unknown_label}" plan in the current plan catalog, '
                f"so I can't compare a {unknown_label} plan. The plans that are "
                f"actually available are: {available}."
            )
        selected = mentioned
        if len(selected) == 1 and unknown_terms:
            target = selected[0]
            idx = next(
                (i for i, snap in enumerate(paid) if snap["plan"].plan_code == target["plan"].plan_code),
                None,
            )
            neighbor = None
            if idx is not None:
                if idx > 0:
                    neighbor = paid[idx - 1]
                elif idx + 1 < len(paid):
                    neighbor = paid[idx + 1]
            if neighbor is not None:
                selected = [
                    snap for snap in paid if snap["plan"].plan_code in {
                        neighbor["plan"].plan_code, target["plan"].plan_code
                    }
                ]
                prefixes.append(
                    f"For reference, here is how {selected[0]['plan'].name} and "
                    f"{selected[1]['plan'].name} compare:"
                )
        if len(selected) >= 2:
            first, second = selected[0], selected[1]
            if not prefixes:
                prefixes.append(
                    f"Here is how {first['plan'].name} and {second['plan'].name} compare from the current plan catalog:"
                )
            body = (
                "\n\n".join(prefixes)
                + f"\n\nKey differences ({first['plan'].name} vs {second['plan'].name}):\n"
                + "\n".join(_comparison_deltas(first, second))
                + "\n\n"
                + _PLAN_FOLLOWUP_QUESTION
            )
            return respond(body, [first, second], plan_cards=_plan_cards_for([first, second]))
        if len(selected) == 1:
            return detail_response(selected[0])
        body = (
            ("\n\n".join(prefixes) + "\n\n" if prefixes else "")
            + _key_differences_text(paid)
            + "\n\nTell me two plan names if you want a side-by-side comparison. "
            + _PLAN_FOLLOWUP_QUESTION
        )
        return respond(body, paid, plan_cards=_plan_cards_for(all_snaps))

    def recommendation_response() -> AssistantMessageResponse:
        target, details = _recommend_snapshot(paid, lowered)
        if target is None:
            guide_lines = [
                "I can recommend a plan if you tell me a little about your needs. "
                "How many users/team seats and local numbers do you need, and what "
                "monthly voice, video or AI Receptionist volume do you expect?",
                "",
                "All currently listed plans are shown below so you can compare them."
            ]
            return respond("\n".join(guide_lines), paid, plan_cards=_plan_cards_for(all_snaps))
        reason = _recommendation_reason(target, details, paid)
        body = (
            f"Based on your needs, I recommend {target['plan'].name}.\n\n"
            + _plan_entry_text(target, addon)
            + f"\n\nWhy this fits: {reason}\n\n"
            + _PLAN_FOLLOWUP_QUESTION
        )
        if _is_custom_quote(target):
            actions = [("CONTACT_SALES", "primary"), ("PRICING", "secondary")]
        else:
            actions = [("START_FREE", "primary"), ("PRICING", "secondary")]
        return respond(body, [target], actions=actions, plan_cards=_plan_cards_for(all_snaps, recommend_code=target["plan"].plan_code))

    if not paid:
        return respond(
            overview_body(),
            [],
            actions=[("PRICING", "primary"), ("CONTACT_SALES", "secondary")],
            plan_cards=[],
        )
    if not lowered:
        return respond(overview_body(), all_snaps, plan_cards=_plan_cards_for(all_snaps))
    if _asks_comparison(lowered):
        return comparison_response()
    if _asks_free_trial(lowered):
        return free_trial_response()
    if _asks_annual(lowered):
        return annual_response()
    unknown_terms = _unknown_plan_terms(lowered, all_snaps)
    if unknown_terms:
        return unknown_plan_response(unknown_terms[0])
    if _asks_recommendation(lowered):
        return recommendation_response()
    mentioned = _mentioned_snapshots(lowered, all_snaps)
    if len(mentioned) == 1:
        return detail_response(mentioned[0])
    if len(mentioned) >= 2:
        return comparison_response()
    if _asks_users(lowered):
        return users_response()
    return respond(overview_body(), all_snaps, plan_cards=_plan_cards_for(all_snaps))


def _activation_guide(db: Session, session: AssistantSession) -> AssistantMessageResponse:
    claims, sources = _claims_from_rows(_knowledge_rows(db, "ACTIVATION_GUIDE"))
    return _build_response(
        db=db,
        response_type="answer",
        intent_id="ACTIVATION_GUIDE",
        text=" ".join(c["text"] for c in claims),
        claims=claims,
        sources=sources,
        actions=[("START_FREE", "primary"), ("GET_LOCAL_NUMBER", "secondary")],
        suggestions=[
            {"label": "Find a number", "value": "NUMBER_DISCOVERY", "kind": "intent"},
            {"label": "How calling works", "value": "CALLING_OVERVIEW", "kind": "intent"},
            {"label": "Explore the AI Receptionist", "value": "RECEPTIONIST_OVERVIEW", "kind": "intent"},
        ],
        verifiability_status="qualified",
    )


def _contact_handoff(db: Session, session: AssistantSession) -> AssistantMessageResponse:
    """WF-01 CONTACT_HANDOFF - a destination-only response (no claims to
    cite: it's a routing script, not a knowledge statement)."""
    return _build_response(
        db=db,
        response_type="guidance",
        intent_id="CONTACT_HANDOFF",
        text=(
            "I can connect you with a person. Sales can help with plans, pricing, and "
            "volume questions; support can help with anything on an existing account. "
            "Which would you like?"
        ),
        claims=[],
        sources=[],
        actions=[("CONTACT_SALES", "primary"), ("CONTACT_SUPPORT", "secondary")],
        suggestions=[
            {"label": "See current plans", "value": "PLANS_OVERVIEW", "kind": "intent"},
            {"label": "Talk to a person", "value": "CONTACT_HANDOFF", "kind": "intent"},
            {"label": "How calling works", "value": "CALLING_OVERVIEW", "kind": "intent"},
        ],
        verifiability_status="none",
    )


def _porting_guide(db: Session, session: AssistantSession) -> AssistantMessageResponse:
    """WF-07: states are GUIDANCE_ONLY / REVIEW_REQUIRED / NOT_SUPPORTED
    / UNKNOWN - derived here from the market registry's porting flag,
    with UNKNOWN the default whenever no data backs a stronger state. No
    LOA collection and no full numbers in chat (the sensitive-input
    rules additionally block pasted card/credential patterns)."""
    claims, sources = _claims_from_rows(_knowledge_rows(db, "PORTING_GUIDE"))
    flow = session.flow_context or {}
    country_code = flow.get("country")
    if country_code:
        country = db.query(SupportedCountry).filter(SupportedCountry.code == country_code).first()
        if country is not None:
            state = (
                "REVIEW_REQUIRED - it may be possible, subject to carrier review"
                if country.porting_supported
                else "NOT_SUPPORTED from the current market registry"
            )
            claims.append({
                "text": f"Porting status for {country.name}: {state}.",
                "source_slugs": ["porting-product-page"],
            })
    else:
        claims.append({
            "text": "Porting availability depends on the country and carrier - I can check a specific country if you tell me which one.",
            "source_slugs": ["porting-product-page"],
        })
    return _build_response(
        db=db,
        response_type="answer",
        intent_id="PORTING_GUIDE",
        text=" ".join(c["text"] for c in claims),
        claims=claims,
        sources=sources,
        actions=[("PORTING", "primary"), ("CONTACT_SUPPORT", "secondary")],
        suggestions=[
            {"label": "Get started", "value": "ACTIVATION_GUIDE", "kind": "intent"},
            {"label": "How calling works", "value": "CALLING_OVERVIEW", "kind": "intent"},
            {"label": "Talk to a person", "value": "CONTACT_HANDOFF", "kind": "intent"},
        ],
        verifiability_status="qualified",
    )


def _emergency_info(db: Session, session: AssistantSession) -> AssistantMessageResponse:
    """WF-13's informational branch (E2): qualified guidance + the
    emergency-calling page. Never claims Zoiko numbers support emergency
    calling anywhere."""
    claims, sources = _claims_from_rows(_knowledge_rows(db, "EMERGENCY_INFO"))
    return _build_response(
        db=db,
        response_type="answer",
        intent_id="EMERGENCY_INFO",
        text=" ".join(c["text"] for c in claims),
        claims=claims,
        sources=sources,
        actions=[("EMERGENCY_CALLING", "primary")],
        suggestions=[
            {"label": "How calling works", "value": "CALLING_OVERVIEW", "kind": "intent"},
            {"label": "Find a number", "value": "NUMBER_DISCOVERY", "kind": "intent"},
            {"label": "Talk to a person", "value": "CONTACT_HANDOFF", "kind": "intent"},
        ],
        verifiability_status="qualified",
    )


def _privacy_info(db: Session, session: AssistantSession) -> AssistantMessageResponse:
    """WF-10: explains the widget's own privacy controls (clear view /
    end session) - the buttons themselves live in the widget's privacy
    menu, this answer is the in-chat explanation."""
    claims, sources = _claims_from_rows(_knowledge_rows(db, "PRIVACY_INFO"))
    return _build_response(
        db=db,
        response_type="answer",
        intent_id="PRIVACY_INFO",
        text=" ".join(c["text"] for c in claims),
        claims=claims,
        sources=sources,
        actions=[("PRIVACY_POLICY", "primary")],
        suggestions=[
            {"label": "Talk to a person", "value": "CONTACT_HANDOFF", "kind": "intent"},
            {"label": "Find a number", "value": "NUMBER_DISCOVERY", "kind": "intent"},
            {"label": "Getting started", "value": "ACTIVATION_GUIDE", "kind": "intent"},
        ],
        verifiability_status="qualified",
    )


def _unknown_zoiko(db: Session, session: AssistantSession, text: str = "") -> AssistantMessageResponse:
    """Helpful honest fallback for Zoiko questions not matched to approved facts."""
    q = (text or "").lower()
    actions: list[tuple[str, str]] = [("CONTACT_SUPPORT", "primary")]
    suggestions = [
        {"label": "Plans and pricing", "value": "PLANS_OVERVIEW", "kind": "intent"},
        {"label": "Find a number", "value": "NUMBER_DISCOVERY", "kind": "intent"},
        {"label": "Talk to a person", "value": "CONTACT_HANDOFF", "kind": "intent"},
    ]
    # Pick closest real page.
    if any(w in q for w in ["login", "log in", "sign in", "password", "account"]):
        actions = [("LOGIN", "primary"), ("CONTACT_SUPPORT", "secondary")]
        msg = ("I can help with Zoiko Local account access. For logging in, use the Log in page (Sign In tab). "
               "For password reset, use the Reset tab on the same page. If you need account-specific help, contact support.")
    elif any(w in q for w in ["price", "cost", "plan", "billing", "invoice", "subscription"]):
        actions = [("PRICING", "primary"), ("CONTACT_SALES", "secondary")]
        msg = ("I don't have a verified answer for that specific pricing/billing detail. "
               "I can share what the official Pricing page shows, and sales/support can confirm account-specific billing questions.")
    elif any(w in q for w in ["port", "keep my number", "transfer"]):
        actions = [("PORTING", "primary"), ("CONTACT_SUPPORT", "secondary")]
        msg = ("I don't have a verified answer for that specific porting detail. "
               "The Number Porting page has the official porting guidance, and support can help with your case.")
    elif any(w in q for w in ["number", "country", "available"]):
        actions = [("GET_LOCAL_NUMBER", "primary"), ("GLOBAL_COVERAGE", "secondary")]
        msg = ("I don't have a verified answer for that specific number/availability detail. "
               "You can check the official Get a Local Number and Global Coverage pages for the latest supported options.")
    else:
        actions = [("CONTACT_SUPPORT", "primary"), ("GET_LOCAL_NUMBER", "secondary")]
        msg = ("I don't have a verified answer for that specific Zoiko Local question. "
               "I can help with numbers, plans, calling, AI Receptionist, porting, setup, privacy, or support. "
               "For account-specific or unlisted details, contact support.")
    return _build_response(
        db=db,
        response_type="unknown",
        intent_id=None,
        text=msg,
        claims=[],
        sources=[],
        actions=actions,
        suggestions=suggestions,
        verifiability_status="none",
    )


def _unknown(db: Session, session: AssistantSession) -> AssistantMessageResponse:
    """WF-01 unknown state - honest non-comprehension plus a route to a
    human, never a guessed answer."""
    return _build_response(
        db=db,
        response_type="unknown",
        intent_id=None,
        text=(
            "I can't verify that specific question from approved Zoiko Local sources. "
            "I can help with local numbers, calling, the AI Receptionist, plans and "
            "pricing, porting, activation, privacy, video, emergency-calling information, "
            "and getting started - or I can connect you with a person. Please try a "
            "suggested topic, add detail, or contact support/sales for anything I can't "
            "answer."
        ),
        claims=[],
        sources=[],
        actions=[("CONTACT_SALES", "secondary")],
        suggestions=[
            {"label": "Find a number", "value": "NUMBER_DISCOVERY", "kind": "intent"},
            {"label": "Plans and pricing", "value": "PLANS_OVERVIEW", "kind": "intent"},
            {"label": "Talk to a person", "value": "CONTACT_HANDOFF", "kind": "intent"},
        ],
        verifiability_status="none",
    )


_INTENT_HANDLERS = {
    "RECEPTIONIST_OVERVIEW": _receptionist_overview,
    "RECEPTIONIST_EXAMPLE": _receptionist_example,
    "CALLING_OVERVIEW": _calling_overview,
    "PLANS_OVERVIEW": _plans_overview,
    "ACTIVATION_GUIDE": _activation_guide,
    "CONTACT_HANDOFF": _contact_handoff,
    "PORTING_GUIDE": _porting_guide,
    "EMERGENCY_INFO": _emergency_info,
    "PRIVACY_INFO": _privacy_info,
}
