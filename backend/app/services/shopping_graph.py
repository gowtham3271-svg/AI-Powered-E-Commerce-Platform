"""
BuySmart AI Shopping Assistant — LangChain + LangGraph StateGraph Workflow
========================================================================

Architecture Overview (easy to explain in reviews / vivas):
- **LangGraph** orchestrates the multi-step agent as a directed state graph
  (`StateGraph(ShoppingGraphState)`) with conditional routing based on intent:

      START
        │
        ▼
  classify_intent
        │  (conditional edge: route_by_intent)
        ├── greeting / small_talk / off_topic ──► handle_conversation ──────────────┐
        ├── policy_faq ─────────────────────────► retrieve_policy_chunks ──┐        │
        ├── compare ────────────────────────────► retrieve_comparison ─────┤        │
        ├── catalog_overview ───────────────────► retrieve_catalog_overview┤        │
        ├── offers ─────────────────────────────► retrieve_offers ─────────┼──► generate_response
        ├── order_status ───────────────────────► retrieve_orders ─────────┤        │     │
        └── product_search ──► retrieve_products ► retrieve_policy_chunks ─┘        ▼     ▼
                                                                               validate_grounding
                                                                                      │
                                                                                      ▼
                                                                                     END

- **LangChain** provides the LLM abstraction and prompt pipeline inside the graph:
  `ChatPromptTemplate` + `MessagesPlaceholder` (multi-turn memory from PostgreSQL)
  piped via LCEL (`|`) into `ChatGoogleGenerativeAI(transport="rest")` and
  `StrOutputParser()`.

- **Safety & Grounding**:
  - Database session (`db`) is passed via `RunnableConfig["configurable"]["db"]`
    so graph state remains 100% JSON-serializable.
  - Known retired/unavailable Gemini models fail over fast (<1s per hop, REST
    transport, no gRPC stalls) to verified active Flash-Lite models, with an
    intent-specific deterministic fallback if Gemini is unreachable or unconfigured.
  - `validate_grounding` strips any hallucinated `[Name](#product-ID)` links that
    are not present in the SQL ground-truth records before returning.
"""

import re
from typing import Any, Dict, List, Optional, Tuple, TypedDict

from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.category import Category
from app.models.document import Document
from app.models.order import Order
from app.models.product import Product
from app.services.recommendation_service import RecommendationService

# Models confirmed unavailable / retired / timing out on current Gemini API keys.
# Ordered fallback guarantees fast (<2s) responses even if an older env var is set.
_RETIRED_MODELS = {
    "gemini-1.5-flash",
    "gemini-1.5-pro",
    "gemini-2.0-flash",
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
}
_DEFAULT_ACTIVE_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-flash-lite-latest",
]

# Intent classification patterns
_GREETING_RE = re.compile(
    r"^(hi+|hello+|hey+|yo+|namaste|howdy|sup|greetings|"
    r"good\s*(morning|afternoon|evening|night))(?:\s+(?:there|ai|bot|buysmart|team|assistant|everyone))?[\s!.?]*$",
    re.IGNORECASE,
)
_HOW_ARE_YOU_RE = re.compile(
    r"\b(how are you|how are u|how r u|how's it going|how do you do|"
    r"what's up|whatsup|whats up|how is it going|how you doing)\b",
    re.IGNORECASE,
)
_THANKS_RE = re.compile(
    r"^(thanks|thank you|thx|ty|many thanks|thank u|appreciate it|awesome thanks)[\s!.?]*$",
    re.IGNORECASE,
)
_BYE_RE = re.compile(
    r"^(bye+|goodbye|see you|see ya|later|have a (?:good|great|nice) day|take care|cya)[\s!.?]*$",
    re.IGNORECASE,
)
_IDENTITY_RE = re.compile(
    r"\b(who are you|what are you|what can you do|how can you help|"
    r"what is buysmart|help me|how does this work|your name|what do you do)\b",
    re.IGNORECASE,
)
_OFFER_RE = re.compile(
    r"\b(coupons?|promos?|promo\s*codes?|discounts?|offers?|deals?|vouchers?|sales?|cashback)\b",
    re.IGNORECASE,
)
_COMPARE_RE = re.compile(
    r"\b(compare|versus|vs\.?|difference between|which is better|better between|side[\s-]by[\s-]side)\b",
    re.IGNORECASE,
)
_CATALOG_RE = re.compile(
    r"\b(what do you sell|what products|what categories|all products|all categories|"
    r"show (?:me )?(?:the )?catalog|catalog|departments|what do you have|browse all|"
    r"list (?:all )?(?:products|categories))\b",
    re.IGNORECASE,
)
_ORDER_STATUS_RE = re.compile(
    r"\b(my orders?|order status|track (?:my )?order|where is my order|"
    r"recent orders?|order history|past orders?|my purchases?)\b",
    re.IGNORECASE,
)
_FOLLOWUP_RE = re.compile(
    r"\b(these|those|them|first one|second one|third one|last one|"
    r"previous one|cheapest one|best one|which one|its battery|its camera|"
    r"its price|its warranty|is it in stock|tell me more|more details)\b",
    re.IGNORECASE,
)
_POLICY_STRONG_RE = re.compile(
    r"\b(return(?:s|ing)?|refund(?:s|ing)?|replace(?:ment)?|exchange(?:s)?|"
    r"shipping|delivery|dispatch|courier|track(?:ing)?|warranty|guarantee|genuine|authentic|"
    r"payment(?:s)?|upi|cod|cash on delivery|net\s*banking|emi|card payment|"
    r"gst invoice|policy|policies|student discount|price match)\b",
    re.IGNORECASE,
)
_SHOPPING_ACTION_RE = re.compile(
    r"\b(buy|shop|purchase|recommend|suggest|find|show|need|want|looking for|"
    r"budget|price|cost|cheap|affordable|premium|flagship|best|top|good|"
    r"under|below|above|between|around|stock|available|specs?|specifications?|"
    r"battery|camera|processor|gpu|ram|storage|display|screen|oled|amoled|"
    r"charging|wireless|bluetooth|gps|gaming|coding|programming|ml|student|"
    r"college|work|office|travel|music|fitness|running|noise|anc|waterproof)\b",
    re.IGNORECASE,
)
_OFF_TOPIC_RE = re.compile(
    r"\b(weather|temperature|forecast|joke|poem|story|essay|recipe|cook|"
    r"cricket|football|movie|song|lyrics|capital of|president of|prime minister|"
    r"translate|homework|solve\s+\d|write (?:a )?(?:python|java|c\+\+|html|code|script)|"
    r"who won|stock market|bitcoin|horoscope)\b",
    re.IGNORECASE,
)

# Verified store facts grounded in seed_data.py and CartDrawer.tsx
VERIFIED_OFFERS = [
    ("BUYSMART10", "10% instant discount on your entire bag at checkout."),
    ("WELCOME10", "10% welcome discount (applies the same 10% offer code)."),
    ("Free Standard Shipping", "Complimentary shipping on all orders above ₹999."),
    ("7-Day Replacement", "Eligible returns/replacements within 7 calendar days of delivery."),
]


class ShoppingGraphState(TypedDict, total=False):
    """Serializable state dictionary passed between LangGraph nodes."""
    query: str
    chat_history: List[Tuple[str, str]]
    user_id: Optional[int]
    session_id: Optional[int]

    intent: str
    sub_intent: Optional[str]
    parsed_intent: Dict[str, Any]
    history_product_ids: List[int]

    matched_products: List[Dict[str, Any]]
    budget_note: Optional[str]
    retrieved_chunks: List[Dict[str, Any]]
    comparison_data: Optional[Dict[str, Any]]
    catalog_categories: List[Dict[str, Any]]
    user_orders: List[Dict[str, Any]]
    sources: List[str]

    draft_reply: str
    final_reply: str
    model_used: Optional[str]
    graph_steps: List[str]


# ---------------------------------------------------------------------------
# Helpers: serialization, candidate models, LangChain LCEL invocation
# ---------------------------------------------------------------------------

def format_product_display_name(name: str, brand: str) -> str:
    """Avoids duplicated brand prefixes like 'ASUS ASUS TUF Gaming F15'."""
    if name.lower().startswith(brand.lower()):
        return name
    return f"{brand} {name}"


def _serialize_product(p: Product, reason: str = "Matches your shopping requirements.") -> Dict[str, Any]:
    return {
        "id": p.id,
        "name": p.name,
        "display_name": format_product_display_name(p.name, p.brand),
        "brand": p.brand,
        "category_id": p.category_id,
        "category_name": p.category.name if getattr(p, "category", None) else None,
        "price": float(p.price),
        "stock_quantity": int(p.stock_quantity),
        "description": p.description,
        "image_url": p.image_url,
        "specifications": p.specs_dict,
        "reason": reason,
    }


def _extract_product_ids_from_history(chat_history: List[Tuple[str, str]]) -> List[int]:
    """Pulls product IDs from the most recent assistant message's #product-ID links."""
    for role, content in reversed(chat_history):
        if role == "assistant":
            ids = [int(m) for m in re.findall(r"#product-(\d+)", content)]
            if ids:
                return list(dict.fromkeys(ids))
    return []


def _record_step(state: ShoppingGraphState, node_name: str) -> List[str]:
    return list(state.get("graph_steps") or []) + [node_name]


def _get_db(config: RunnableConfig) -> Optional[Session]:
    return (config or {}).get("configurable", {}).get("db")


def get_candidate_gemini_models() -> List[str]:
    """Returns ordered list of healthy Gemini models, skipping known-retired ones."""
    models: List[str] = []
    configured = (settings.GEMINI_MODEL or "").strip()
    if configured and configured not in _RETIRED_MODELS:
        # Place slow/timed-out gemini-3.5-flash behind verified Flash-Lite models
        if configured != "gemini-3.5-flash":
            models.append(configured)
    for m in _DEFAULT_ACTIVE_MODELS:
        if m not in models:
            models.append(m)
    return models


def build_lc_history(history: Optional[List[Tuple[str, str]]]) -> List[Any]:
    """Converts persisted (role, message) tuples into LangChain message objects."""
    if not history:
        return []
    messages: List[Any] = []
    for role, content in history[-6:]:
        if role == "user":
            messages.append(HumanMessage(content=content))
        elif role == "assistant":
            messages.append(AIMessage(content=content))
    return messages


def invoke_langchain_gemini(
    prompt: str,
    *,
    system_prompt: str,
    history: Optional[List[Tuple[str, str]]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """
    Runs a LangChain LCEL chain:
      ChatPromptTemplate | ChatGoogleGenerativeAI(transport='rest') | StrOutputParser

    Returns (reply_text, model_name_used), or (None, None) if no key is configured
    or every candidate model fails.
    """
    api_key = (settings.GEMINI_API_KEY or "").strip()
    if not api_key or api_key.startswith("your_"):
        return None, None

    try:
        import langchain_google_genai

        chat_prompt = ChatPromptTemplate.from_messages([
            ("system", "{system_instruction}"),
            MessagesPlaceholder(variable_name="history"),
            ("human", "{user_input}"),
        ])
        lc_history = build_lc_history(history)
        parser = StrOutputParser()

        for model_name in get_candidate_gemini_models():
            try:
                llm = langchain_google_genai.ChatGoogleGenerativeAI(
                    model=model_name,
                    google_api_key=api_key,
                    temperature=0.2,
                    max_retries=0,
                    timeout=8,
                    transport="rest",
                )
                chain = chat_prompt | llm | parser
                reply = chain.invoke({
                    "system_instruction": system_prompt,
                    "history": lc_history,
                    "user_input": prompt,
                })
                if reply and reply.strip():
                    return reply.strip(), model_name
            except Exception as err:
                safe_err = str(err).replace(api_key, "[REDACTED]")[:180]
                print(f"LangChain Gemini fallback ({model_name}): {type(err).__name__}: {safe_err}")
    except Exception as setup_err:
        print(f"LangChain Gemini setup error: {setup_err}")

    return None, None


# ---------------------------------------------------------------------------
# Deterministic Intent-Specific Fallbacks (used only if Gemini is unavailable)
# ---------------------------------------------------------------------------

def _fallback_conversation(sub_intent: str, query: str) -> str:
    if sub_intent == "how_are_you":
        return (
            "### I'm doing great, thanks for asking!\n\n"
            "I'm **BuySmart AI**, ready to help you find electronics, compare specs, "
            "check store policies, or track your orders.\n\n"
            "Tell me what you're shopping for (for example, *\"laptop under ₹60,000 for coding\"* "
            "or *\"best camera phone under ₹25,000\"*)!"
        )
    if sub_intent == "thanks":
        return "You're very welcome! Let me know anytime you need help comparing specs, checking stock, or exploring deals."
    if sub_intent == "bye":
        return "Goodbye! Come back anytime you need product recommendations or order assistance."
    if sub_intent == "identity":
        return (
            "### Hi! I'm BuySmart AI Shopping Assistant\n\n"
            "I'm powered by **LangGraph**, **LangChain**, and **RAG** over BuySmart's live PostgreSQL catalog and policy docs.\n\n"
            "**What you can ask me:**\n"
            "- *\"Suggest a gaming and ML laptop under ₹60,000\"*\n"
            "- *\"Compare ASUS TUF Gaming F15 vs Acer Swift Go 14 OLED\"*\n"
            "- *\"What is the 7-day return and replacement policy?\"*\n"
            "- *\"What coupons or offers are available?\"*\n"
            "- *\"Show my recent orders\"* (when signed in)"
        )
    if sub_intent == "off_topic":
        return (
            f"I'm focused on helping you shop at **BuySmart**, so I can't answer *\"{query.strip()}\"* directly.\n\n"
            "Ask me about **smartphones, laptops, headphones, smartwatches, accessories**, "
            "product comparisons, coupons, shipping, warranty, or your orders!"
        )
    # Default greeting
    return (
        "### Hello! Welcome to BuySmart\n\n"
        "How can I help you shop today? You can ask me to:\n"
        "- Find products by budget & use case (*\"laptop under ₹60,000 for ML\"*)\n"
        "- Compare two models side by side\n"
        "- Check **shipping, return, refund, or warranty** policies\n"
        "- View active promo codes or your recent orders"
    )


def _fallback_product_search(state: ShoppingGraphState) -> str:
    products = state.get("matched_products") or []
    parsed = state.get("parsed_intent") or {}
    chunks = state.get("retrieved_chunks") or []
    budget_note = state.get("budget_note")

    lines: List[str] = []
    if products:
        lines.append("Here are the top verified options based on your request:\n")
        highlight_keys = [
            "Processor", "GPU", "RAM", "Storage", "Display",
            "Battery", "Rear Camera", "Camera", "Noise Cancellation",
        ]
        for i, p in enumerate(products, 1):
            specs = p.get("specifications") or {}
            spec_parts = [f"{k}: {specs[k]}" for k in highlight_keys if k in specs]
            specs_summary = f" ({', '.join(spec_parts[:5])})" if spec_parts else ""
            stock_str = (
                f"In Stock ({p['stock_quantity']} available)"
                if p["stock_quantity"] > 0
                else "Currently Out of Stock"
            )
            lines.append(f"### {i}. [{p['display_name']}](#product-{p['id']})")
            lines.append(f"- **Price**: ₹{p['price']:,.2f}")
            lines.append(f"- **Availability**: {stock_str}")
            lines.append(f"- **Specs**: {p['description']}{specs_summary}")
            lines.append("")

        max_b = parsed.get("max_budget")
        if max_b:
            within = [p for p in products if p["price"] <= max_b]
            if len(within) == len(products):
                lines.append(f"> **Budget Check**: All recommended items are strictly within your budget of ₹{max_b:,.2f}.\n")
            elif within:
                lines.append(
                    f"> **Budget Check**: {len(within)} of {len(products)} options are strictly under "
                    f"₹{max_b:,.2f} (plus close alternatives within 5%).\n"
                )
    elif budget_note:
        lines.append(f"### No Exact Match Found\n\n{budget_note}\n")
    else:
        lines.append(
            "I couldn't find a matching product in BuySmart's current catalog for that query.\n\n"
            "We currently carry **Smartphones, Laptops, Headphones, Smartwatches, and Accessories**. "
            "Try searching by category, brand (e.g., Apple, ASUS, Lenovo, OnePlus, Sony, Samsung), or budget!"
        )

    policy_chunks = [c for c in chunks if c.get("document_type") == "policy"]
    if policy_chunks and (products or not budget_note):
        lines.append("### Store Policy & Verified Guide")
        for c in policy_chunks[:2]:
            lines.append(f"{c['chunk_text'].strip()}\n")

    return "\n".join(lines).strip()


def _fallback_policy(state: ShoppingGraphState) -> str:
    chunks = state.get("retrieved_chunks") or []
    if not chunks:
        return (
            "I couldn't find specific policy text for that question in the knowledge base. "
            "BuySmart offers free standard shipping above ₹999, a 7-day replacement/return window, "
            "and official manufacturer warranty on all genuine electronics."
        )
    lines = ["### Store Policy & Verified Guide\n"]
    for c in chunks[:3]:
        lines.append(f"{c['chunk_text'].strip()}\n")
    return "\n".join(lines).strip()


def _fallback_compare(state: ShoppingGraphState) -> str:
    comp = state.get("comparison_data") or {}
    products = comp.get("products") or []
    diffs = comp.get("differences") or {}
    if len(products) < 2:
        return (
            "Please tell me **which two products** you'd like to compare "
            "(for example, *\"Compare ASUS TUF Gaming F15 vs Acer Swift Go 14 OLED\"* "
            "or *\"Compare OnePlus Nord CE 4 vs Redmi Note 13 Pro\"*)."
        )

    headers = ["Specification"] + [format_product_display_name(p["name"], p["brand"]) for p in products]
    lines = [
        "### Side-by-Side Comparison\n",
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---"] * len(headers)) + " |",
    ]
    for spec_key, values in list(diffs.items())[:12]:
        row = [spec_key] + [str(values.get(p["name"], "N/A")) for p in products]
        lines.append("| " + " | ".join(row) + " |")
    lines.append("")
    for p in products:
        disp = format_product_display_name(p["name"], p["brand"])
        lines.append(f"- [{disp}](#product-{p['id']}) — **₹{p['price']:,.2f}** ({'In Stock' if p['stock_quantity'] > 0 else 'Out of Stock'})")
    return "\n".join(lines).strip()


def _fallback_catalog(state: ShoppingGraphState) -> str:
    cats = state.get("catalog_categories") or []
    products = state.get("matched_products") or []
    lines = ["### BuySmart Product Departments\n"]
    for c in cats:
        lines.append(f"- **{c['name']}** ({c['count']} items): {c['description']}")
    if products:
        lines.append("\n### Featured Highlights\n")
        for p in products:
            lines.append(f"- [{p['display_name']}](#product-{p['id']}) ({p.get('category_name') or 'Electronics'}) — **₹{p['price']:,.2f}**")
    return "\n".join(lines).strip()


def _fallback_offers(state: ShoppingGraphState) -> str:
    products = state.get("matched_products") or []
    lines = ["### Active BuySmart Offers & Coupons\n"]
    for label, desc in VERIFIED_OFFERS:
        lines.append(f"- **`{label}`**: {desc}")
    if products:
        lines.append("\n### Top In-Stock Picks Eligible for `BUYSMART10`\n")
        for p in products:
            discounted = round(p["price"] * 0.90, 2)
            lines.append(f"- [{p['display_name']}](#product-{p['id']}) — ₹{p['price']:,.2f} (**₹{discounted:,.2f}** after 10% off)")
    return "\n".join(lines).strip()


def _fallback_orders(state: ShoppingGraphState) -> str:
    user_id = state.get("user_id")
    orders = state.get("user_orders") or []
    if not user_id:
        return (
            "Please **sign in** to view your order history and tracking status. "
            "You can open the [Login page](#login) to access your account."
        )
    if not orders:
        return (
            "You haven't placed any orders yet on this account. "
            "Once you check out, you can track all purchases in [Order History](#orders)."
        )
    lines = ["### Your Recent Orders\n"]
    for o in orders:
        items_desc = ", ".join(f"{it['quantity']}× {it['name']}" for it in o["items"]) or "Order items"
        lines.append(
            f"- **Order #{o['id']}** ({o['status'].title()}) — **₹{o['total_amount']:,.2f}** "
            f"on {o['created_at'][:10]} | {items_desc}"
        )
    lines.append("\nView full receipts inside [Order History](#orders).")
    return "\n".join(lines).strip()


# ---------------------------------------------------------------------------
# LangGraph Nodes
# ---------------------------------------------------------------------------

def classify_intent_node(state: ShoppingGraphState, config: RunnableConfig) -> Dict[str, Any]:
    """Node 1: Classifies user intent, extracts constraints, and resolves history refs."""
    query = (state.get("query") or "").strip()
    lower = query.lower()
    history = state.get("chat_history") or []
    parsed = RecommendationService.parse_query_intent(query)
    history_ids = _extract_product_ids_from_history(history)
    steps = _record_step(state, "classify_intent")

    has_catalog_signal = bool(
        parsed.get("max_budget")
        or parsed.get("min_budget")
        or parsed.get("category_hint")
        or parsed.get("brand_hints")
        or parsed.get("keywords")
    )
    has_offer_term = bool(_OFFER_RE.search(lower))
    has_compare_term = bool(_COMPARE_RE.search(lower))
    has_catalog_term = bool(_CATALOG_RE.search(lower))
    has_order_term = bool(_ORDER_STATUS_RE.search(lower))
    has_policy_term = bool(_POLICY_STRONG_RE.search(lower))
    has_followup_term = bool(_FOLLOWUP_RE.search(lower)) and bool(history_ids)

    intent = "product_search"
    sub_intent: Optional[str] = None

    # 1. Pure conversational turns (no product/policy/order request attached)
    has_domain_request = has_catalog_signal or has_offer_term or has_compare_term or has_catalog_term or has_order_term or has_policy_term or has_followup_term
    if not has_domain_request:
        if _HOW_ARE_YOU_RE.search(lower):
            intent, sub_intent = "small_talk", "how_are_you"
        elif _THANKS_RE.search(lower):
            intent, sub_intent = "small_talk", "thanks"
        elif _BYE_RE.search(lower):
            intent, sub_intent = "small_talk", "bye"
        elif _IDENTITY_RE.search(lower):
            intent, sub_intent = "small_talk", "identity"
        elif _GREETING_RE.search(lower):
            intent, sub_intent = "greeting", "greeting"
        elif _OFF_TOPIC_RE.search(lower):
            intent, sub_intent = "off_topic", "off_topic"
        elif not _SHOPPING_ACTION_RE.search(lower):
            # Guard against random non-shopping chat hitting product recommendations
            db = _get_db(config)
            has_db_hit = False
            if db is not None:
                tokens = [t for t in re.findall(r"[a-z0-9\-]{3,}", lower) if t not in {"the", "and", "for", "you", "are", "this", "that", "what", "how", "why", "can", "who", "tell", "about", "with", "does"}]
                if tokens:
                    for p in db.query(Product.name, Product.brand, Product.description, Product.specifications).all():
                        text_blob = f"{p[0]} {p[1]} {p[2] or ''} {p[3] or ''}".lower()
                        if any(tok in text_blob for tok in tokens):
                            has_db_hit = True
                            break
            if not has_db_hit:
                intent, sub_intent = "off_topic", "off_topic"

    # 2. Domain-specific intents
    if intent == "product_search":
        if has_order_term and not has_catalog_signal:
            intent = "order_status"
        elif has_compare_term:
            intent = "compare"
        elif has_offer_term and not (parsed.get("category_hint") or parsed.get("max_budget")):
            intent = "offers"
        elif has_catalog_term and not (parsed.get("category_hint") or parsed.get("brand_hints") or parsed.get("max_budget")):
            intent = "catalog_overview"
        elif (parsed.get("is_policy_query") or has_policy_term) and not has_catalog_signal and not has_followup_term:
            intent = "policy_faq"

    return {
        "intent": intent,
        "sub_intent": sub_intent,
        "parsed_intent": parsed,
        "history_product_ids": history_ids,
        "graph_steps": steps,
    }


def route_by_intent(state: ShoppingGraphState) -> str:
    """Conditional edge router in LangGraph."""
    intent = state.get("intent", "product_search")
    if intent in ("greeting", "small_talk", "off_topic"):
        return "handle_conversation"
    if intent == "policy_faq":
        return "retrieve_policy_chunks"
    if intent == "compare":
        return "retrieve_comparison"
    if intent == "catalog_overview":
        return "retrieve_catalog_overview"
    if intent == "offers":
        return "retrieve_offers"
    if intent == "order_status":
        return "retrieve_orders"
    return "retrieve_products"


def handle_conversation_node(state: ShoppingGraphState, config: RunnableConfig) -> Dict[str, Any]:
    """Handles greetings, small talk, identity, and polite off-topic redirects (no product spam)."""
    intent = state.get("intent", "greeting")
    sub_intent = state.get("sub_intent") or intent
    query = state.get("query") or ""
    history = state.get("chat_history") or []
    steps = _record_step(state, "handle_conversation")

    fallback = _fallback_conversation(sub_intent, query)
    sys_prompt = (
        "You are BuySmart AI, a friendly, concise e-commerce shopping assistant for an electronics store "
        "(Smartphones, Laptops, Headphones, Smartwatches, Accessories). "
        "Reply warmly in 1-3 short sentences (or brief bullet suggestions if greeting/identity). "
        "NEVER invent specific products, prices, or policies. "
        "If the user goes off-topic (weather, jokes, math, coding homework, politics), politely decline "
        "and steer them back to shopping on BuySmart."
    )
    llm_reply, model_used = invoke_langchain_gemini(
        query, system_prompt=sys_prompt, history=history
    )
    final_text = llm_reply or fallback
    return {
        "draft_reply": final_text,
        "model_used": model_used or "deterministic-fallback",
        "sources": ["BuySmart AI Assistant"],
        "matched_products": [],
        "graph_steps": steps,
    }


def retrieve_products_node(state: ShoppingGraphState, config: RunnableConfig) -> Dict[str, Any]:
    """Retrieves SQL-filtered + semantically ranked live products from the database."""
    db = _get_db(config)
    query = state.get("query") or ""
    lower = query.lower()
    parsed = state.get("parsed_intent") or {}
    history_ids = state.get("history_product_ids") or []
    steps = _record_step(state, "retrieve_products")

    if db is None:
        return {"matched_products": [], "sources": [], "graph_steps": steps}

    # Handle contextual follow-ups referencing items from the previous turn
    if history_ids and _FOLLOWUP_RE.search(lower) and not parsed.get("category_hint") and not parsed.get("brand_hints") and not parsed.get("max_budget"):
        selected_ids = history_ids
        if "first" in lower:
            selected_ids = history_ids[:1]
        elif "second" in lower and len(history_ids) >= 2:
            selected_ids = [history_ids[1]]
        elif "third" in lower and len(history_ids) >= 3:
            selected_ids = [history_ids[2]]
        elif "last" in lower:
            selected_ids = history_ids[-1:]

        rows = db.query(Product).filter(Product.id.in_(selected_ids)).all()
        id_order = {pid: idx for idx, pid in enumerate(selected_ids)}
        rows.sort(key=lambda p: id_order.get(p.id, 99))
        if rows:
            if "cheapest" in lower:
                rows = [min(rows, key=lambda p: p.price)]
            serialized = [_serialize_product(p, "Referenced from your previous question.") for p in rows]
            return {
                "matched_products": serialized,
                "sources": ["BuySmart Verified Product Catalog"],
                "graph_steps": steps,
            }

    products, updated_intent = RecommendationService.get_recommendations(
        db, query, limit=4, strict_relevance=True
    )

    budget_note = None
    if not products and updated_intent.get("category_hint") and updated_intent.get("max_budget"):
        cat_hint = updated_intent["category_hint"]
        cheapest = (
            db.query(Product)
            .join(Category)
            .filter(Category.name.ilike(f"%{cat_hint}%"))
            .order_by(Product.price.asc())
            .first()
        )
        if cheapest:
            disp = format_product_display_name(cheapest.name, cheapest.brand)
            budget_note = (
                f"There are no {cat_hint}s strictly under ₹{updated_intent['max_budget']:,.2f} in our catalog right now. "
                f"Our most affordable {cat_hint} is **{disp}** at **₹{cheapest.price:,.2f}**."
            )

    sources = ["BuySmart Verified Product Catalog"] if products else []
    serialized = [_serialize_product(p) for p in products]
    return {
        "matched_products": serialized,
        "parsed_intent": updated_intent,
        "budget_note": budget_note,
        "sources": sources,
        "graph_steps": steps,
    }


def retrieve_policy_chunks_node(state: ShoppingGraphState, config: RunnableConfig) -> Dict[str, Any]:
    """Retrieves relevant policy/FAQ document chunks via pgvector or cosine similarity."""
    from app.services.rag_service import RAGService

    db = _get_db(config)
    query = state.get("query") or ""
    intent = state.get("intent", "product_search")
    has_products = bool(state.get("matched_products"))
    steps = _record_step(state, "retrieve_policy_chunks")

    if db is None:
        return {"retrieved_chunks": [], "graph_steps": steps}

    raw_chunks = RAGService.retrieve_chunks(db, query, top_k=4)
    min_sim = 0.35 if (intent == "product_search" and has_products) else 0.15
    filtered = [(ch, sc) for ch, sc in raw_chunks if sc >= min_sim]
    if not filtered and raw_chunks and intent == "policy_faq":
        filtered = raw_chunks[:2]

    doc_ids = {ch.document_id for ch, _ in filtered}
    docs_by_id = {
        d.id: d for d in db.query(Document).filter(Document.id.in_(doc_ids)).all()
    } if doc_ids else {}

    serialized_chunks: List[Dict[str, Any]] = []
    sources = list(state.get("sources") or [])
    for ch, score in filtered:
        doc = docs_by_id.get(ch.document_id)
        if intent == "product_search" and has_products and (not doc or doc.document_type != "policy"):
            continue
        title = doc.title if doc else "BuySmart Knowledge Base"
        if title not in sources:
            sources.append(title)
        serialized_chunks.append({
            "id": ch.id,
            "document_id": ch.document_id,
            "document_title": title,
            "document_type": doc.document_type if doc else "faq",
            "chunk_text": ch.chunk_text,
            "score": round(float(score), 4),
        })

    return {
        "retrieved_chunks": serialized_chunks,
        "sources": sources,
        "graph_steps": steps,
    }


def retrieve_comparison_node(state: ShoppingGraphState, config: RunnableConfig) -> Dict[str, Any]:
    """Identifies 2-4 products to compare (from query names/brands or chat history) and builds spec matrix."""
    db = _get_db(config)
    query = (state.get("query") or "").lower()
    history_ids = state.get("history_product_ids") or []
    steps = _record_step(state, "retrieve_comparison")

    if db is None:
        return {"comparison_data": None, "matched_products": [], "graph_steps": steps}

    all_products = db.query(Product).all()
    stopwords = {"compare", "versus", "with", "between", "which", "better", "and", "the", "for", "from", "vs"}
    query_tokens = [t for t in re.findall(r"[a-z0-9\-]+", query) if len(t) >= 2 and t not in stopwords]

    scored: List[Tuple[int, Product]] = []
    for p in all_products:
        name_l = p.name.lower()
        brand_l = p.brand.lower()
        score = 0
        if name_l in query:
            score += 20
        for tok in query_tokens:
            if tok in name_l.split():
                score += 4
            elif len(tok) >= 3 and tok in name_l:
                score += 3
            elif tok == brand_l or (tok == "redmi" and brand_l == "xiaomi"):
                score += 2
        if score > 0:
            scored.append((score, p))

    scored.sort(key=lambda x: x[0], reverse=True)
    chosen: List[Product] = []
    seen_ids = set()
    # Keep top 2 strongly matched items; only add a 3rd if it matches nearly as well
    second_score = scored[1][0] if len(scored) >= 2 else 0
    for sc, p in scored:
        if p.id in seen_ids:
            continue
        if len(chosen) >= 2 and second_score > 0 and sc < second_score * 0.75:
            break
        chosen.append(p)
        seen_ids.add(p.id)
        if len(chosen) == 3:
            break

    # Fall back to products discussed in the previous turn if user said "compare those"
    if len(chosen) < 2 and len(history_ids) >= 2:
        hist_limit = 2 if ("two" in query or "2" in query) else 3
        hist_prods = db.query(Product).filter(Product.id.in_(history_ids[:hist_limit])).all()
        id_order = {pid: idx for idx, pid in enumerate(history_ids)}
        hist_prods.sort(key=lambda p: id_order.get(p.id, 99))
        for p in hist_prods:
            if p.id not in seen_ids:
                chosen.append(p)
                seen_ids.add(p.id)

    if len(chosen) < 2:
        return {
            "comparison_data": {"products": [], "differences": {}},
            "matched_products": [_serialize_product(p) for p in chosen],
            "sources": ["BuySmart Verified Product Catalog"] if chosen else [],
            "graph_steps": steps,
        }

    comp = RecommendationService.compare_products(db, [p.id for p in chosen])
    return {
        "comparison_data": comp,
        "matched_products": [_serialize_product(p, "Selected for side-by-side comparison.") for p in chosen],
        "sources": ["BuySmart Verified Product Catalog"],
        "graph_steps": steps,
    }


def retrieve_catalog_overview_node(state: ShoppingGraphState, config: RunnableConfig) -> Dict[str, Any]:
    """Queries live departments + 1 flagship in-stock product per category."""
    db = _get_db(config)
    steps = _record_step(state, "retrieve_catalog_overview")
    if db is None:
        return {"catalog_categories": [], "matched_products": [], "graph_steps": steps}

    cats = db.query(Category).order_by(Category.id.asc()).all()
    cat_summary = []
    featured: List[Dict[str, Any]] = []
    for c in cats:
        prods = db.query(Product).filter(Product.category_id == c.id).order_by(Product.stock_quantity.desc(), Product.price.asc()).all()
        cat_summary.append({
            "id": c.id,
            "name": c.name,
            "description": c.description or "",
            "count": len(prods),
        })
        in_stock = [p for p in prods if p.stock_quantity > 0]
        if in_stock:
            featured.append(_serialize_product(in_stock[0], f"Popular pick in {c.name}."))

    return {
        "catalog_categories": cat_summary,
        "matched_products": featured,
        "sources": ["BuySmart Verified Product Catalog"],
        "graph_steps": steps,
    }


def retrieve_offers_node(state: ShoppingGraphState, config: RunnableConfig) -> Dict[str, Any]:
    """Returns verified active coupon offers and top eligible products."""
    db = _get_db(config)
    steps = _record_step(state, "retrieve_offers")
    featured: List[Dict[str, Any]] = []
    if db is not None:
        prods = (
            db.query(Product)
            .filter(Product.stock_quantity > 0)
            .order_by(Product.price.desc())
            .limit(3)
            .all()
        )
        featured = [_serialize_product(p, "Eligible for BUYSMART10 (10% off) in Bag.") for p in prods]

    return {
        "matched_products": featured,
        "sources": ["BuySmart Promotions & Shipping Policy"],
        "graph_steps": steps,
    }


def retrieve_orders_node(state: ShoppingGraphState, config: RunnableConfig) -> Dict[str, Any]:
    """Fetches real order history strictly scoped to the authenticated user."""
    db = _get_db(config)
    user_id = state.get("user_id")
    steps = _record_step(state, "retrieve_orders")

    if db is None or not user_id:
        return {
            "user_orders": [],
            "matched_products": [],
            "sources": ["BuySmart Orders Service"],
            "graph_steps": steps,
        }

    orders = (
        db.query(Order)
        .filter(Order.user_id == user_id)
        .order_by(Order.created_at.desc())
        .limit(5)
        .all()
    )
    serialized_orders = []
    for o in orders:
        serialized_orders.append({
            "id": o.id,
            "total_amount": float(o.total_amount),
            "status": o.order_status,
            "created_at": o.created_at.isoformat() if o.created_at else "",
            "items": [
                {
                    "product_id": oi.product_id,
                    "name": oi.product.name if oi.product else f"Product #{oi.product_id}",
                    "quantity": oi.quantity,
                    "unit_price": float(oi.unit_price),
                }
                for oi in o.items
            ],
        })

    return {
        "user_orders": serialized_orders,
        "matched_products": [],
        "sources": ["BuySmart Orders Database"],
        "graph_steps": steps,
    }


def generate_response_node(state: ShoppingGraphState, config: RunnableConfig) -> Dict[str, Any]:
    """Synthesizes a grounded Markdown response using LangChain LCEL + Gemini (with fallback)."""
    intent = state.get("intent", "product_search")
    query = state.get("query") or ""
    history = state.get("chat_history") or []
    products = state.get("matched_products") or []
    chunks = state.get("retrieved_chunks") or []
    steps = _record_step(state, "generate_response")

    # Prepare deterministic fallback tailored to this exact intent
    if intent == "policy_faq":
        fallback = _fallback_policy(state)
    elif intent == "compare":
        fallback = _fallback_compare(state)
    elif intent == "catalog_overview":
        fallback = _fallback_catalog(state)
    elif intent == "offers":
        fallback = _fallback_offers(state)
    elif intent == "order_status":
        fallback = _fallback_orders(state)
    else:
        fallback = _fallback_product_search(state)

    # For unauthenticated order queries, return exact deterministic sign-in prompt immediately
    if intent == "order_status" and not state.get("user_id"):
        return {
            "draft_reply": fallback,
            "model_used": "deterministic-fallback",
            "graph_steps": steps,
        }

    # Build strict ground-truth context block for Gemini
    products_ctx = "\n".join(
        f"- ID: {p['id']} | Display Name: {p['display_name']} | Brand: {p['brand']} | "
        f"Price: ₹{p['price']:,.2f} | Stock: {p['stock_quantity']} | "
        f"Description: {p['description']} | Specs: {p.get('specifications', {})}"
        for p in products
    ) or "None"

    chunks_ctx = "\n\n".join(
        f"[{c['document_title']} ({c['document_type']})]: {c['chunk_text']}"
        for c in chunks
    ) or "None"

    extra_ctx_parts: List[str] = []
    if state.get("budget_note"):
        extra_ctx_parts.append(f"BUDGET AVAILABILITY NOTE:\n{state['budget_note']}")
    if intent == "compare":
        comp = state.get("comparison_data") or {}
        if comp.get("differences"):
            extra_ctx_parts.append(f"COMPARISON MATRIX:\n{comp['differences']}")
    if intent == "catalog_overview" and state.get("catalog_categories"):
        cats_txt = "\n".join(
            f"- {c['name']} ({c['count']} items): {c['description']}"
            for c in state["catalog_categories"]
        )
        extra_ctx_parts.append(f"STORE DEPARTMENTS:\n{cats_txt}")
    if intent == "offers":
        offers_txt = "\n".join(f"- {k}: {v}" for k, v in VERIFIED_OFFERS)
        extra_ctx_parts.append(f"VERIFIED ACTIVE OFFERS:\n{offers_txt}")
    if intent == "order_status":
        orders_txt = "\n".join(
            f"- Order #{o['id']} | Status: {o['status']} | Total: ₹{o['total_amount']:,.2f} | "
            f"Date: {o['created_at'][:10]} | Items: {o['items']}"
            for o in (state.get("user_orders") or [])
        ) or "No orders placed yet."
        extra_ctx_parts.append(f"USER ORDERS (Authenticated):\n{orders_txt}")

    extra_ctx = ("\n\n" + "\n\n".join(extra_ctx_parts)) if extra_ctx_parts else ""

    system_prompt = (
        "You are BuySmart's expert AI Shopping Assistant. Answer factually, concisely, and helpfully in Markdown.\n\n"
        "STRICT GROUNDING RULES:\n"
        "1. NEVER invent product prices, stock counts, specs, coupon codes, order IDs, or store policies. "
        "Use ONLY the grounded data provided in the user prompt.\n"
        "2. Always format prices in Indian Rupees (₹).\n"
        "3. Every time you mention a product from LIVE DATABASE PRODUCTS, link it with the exact Markdown syntax "
        "[Display Name](#product-ID) — e.g., [ASUS TUF Gaming F15](#product-2). Never duplicate the brand name.\n"
        "4. Respect budget limits strictly. If no product fits the budget, explain clearly using the BUDGET AVAILABILITY NOTE.\n"
        "5. For comparisons, present a clean Markdown table plus a concise verdict on which to choose and why.\n"
        "6. For policy/FAQ/offer/order questions, answer directly without inventing unrelated products.\n"
        "7. Link to [Order History](#orders) when discussing order tracking/returns if helpful."
    )

    user_prompt = (
        f"DETECTED INTENT: {intent}\n\n"
        f"USER QUESTION:\n{query}\n\n"
        f"LIVE DATABASE PRODUCTS (Strict Ground Truth):\n{products_ctx}\n\n"
        f"KNOWLEDGE BASE & POLICY CHUNKS:\n{chunks_ctx}"
        f"{extra_ctx}\n\n"
        "Write a clear, helpful, strictly grounded Markdown response:"
    )

    llm_reply, model_used = invoke_langchain_gemini(
        user_prompt, system_prompt=system_prompt, history=history
    )
    return {
        "draft_reply": llm_reply or fallback,
        "model_used": model_used or "deterministic-fallback",
        "graph_steps": steps,
    }


def validate_grounding_node(state: ShoppingGraphState, config: RunnableConfig) -> Dict[str, Any]:
    """
    Final guardrail node:
    - Strips any hallucinated #product-ID links not backed by grounded SQL records.
    - Deduplicates duplicated brand prefixes like '[ASUS ASUS TUF'.
    - Deduplicates source citations while preserving order.
    - Guarantees a non-empty response string.
    """
    steps = _record_step(state, "validate_grounding")
    reply = (state.get("draft_reply") or "").strip()
    allowed_ids = {int(p["id"]) for p in (state.get("matched_products") or []) if "id" in p}

    # Verify every [Label](#product-ID) link matches an actual grounded product in this turn
    def _verify_link(match: re.Match) -> str:
        label = match.group(1)
        pid = int(match.group(2))
        if pid in allowed_ids:
            # Guard against accidental duplicated leading word like "ASUS ASUS ..."
            words = label.split()
            if len(words) >= 2 and words[0].lower() == words[1].lower():
                label = " ".join(words[1:])
            return f"[{label}](#product-{pid})"
        return f"**{label}**"

    reply = re.sub(r"\[([^\]]+)\]\(#product-(\d+)\)", _verify_link, reply)

    if not reply:
        reply = (
            "I'm here to help you explore BuySmart's electronics catalog, compare specs, "
            "or answer policy questions. What are you looking for today?"
        )

    deduped_sources = list(dict.fromkeys(s for s in (state.get("sources") or []) if s))

    return {
        "final_reply": reply,
        "sources": deduped_sources,
        "graph_steps": steps,
    }


# ---------------------------------------------------------------------------
# Compiled Singleton LangGraph Workflow
# ---------------------------------------------------------------------------

_compiled_graph = None


def build_shopping_graph():
    """Constructs and compiles the BuySmart LangGraph StateGraph."""
    builder = StateGraph(ShoppingGraphState)

    builder.add_node("classify_intent", classify_intent_node)
    builder.add_node("handle_conversation", handle_conversation_node)
    builder.add_node("retrieve_products", retrieve_products_node)
    builder.add_node("retrieve_policy_chunks", retrieve_policy_chunks_node)
    builder.add_node("retrieve_comparison", retrieve_comparison_node)
    builder.add_node("retrieve_catalog_overview", retrieve_catalog_overview_node)
    builder.add_node("retrieve_offers", retrieve_offers_node)
    builder.add_node("retrieve_orders", retrieve_orders_node)
    builder.add_node("generate_response", generate_response_node)
    builder.add_node("validate_grounding", validate_grounding_node)

    builder.add_edge(START, "classify_intent")
    builder.add_conditional_edges(
        "classify_intent",
        route_by_intent,
        {
            "handle_conversation": "handle_conversation",
            "retrieve_products": "retrieve_products",
            "retrieve_policy_chunks": "retrieve_policy_chunks",
            "retrieve_comparison": "retrieve_comparison",
            "retrieve_catalog_overview": "retrieve_catalog_overview",
            "retrieve_offers": "retrieve_offers",
            "retrieve_orders": "retrieve_orders",
        },
    )

    builder.add_edge("handle_conversation", "validate_grounding")
    builder.add_edge("retrieve_products", "retrieve_policy_chunks")
    builder.add_edge("retrieve_policy_chunks", "generate_response")
    builder.add_edge("retrieve_comparison", "generate_response")
    builder.add_edge("retrieve_catalog_overview", "generate_response")
    builder.add_edge("retrieve_offers", "generate_response")
    builder.add_edge("retrieve_orders", "generate_response")
    builder.add_edge("generate_response", "validate_grounding")
    builder.add_edge("validate_grounding", END)

    return builder.compile()


def get_shopping_graph():
    """Returns the cached compiled LangGraph instance."""
    global _compiled_graph
    if _compiled_graph is None:
        _compiled_graph = build_shopping_graph()
    return _compiled_graph


def get_graph_metadata() -> Dict[str, Any]:
    """Returns workflow nodes, edges, and Mermaid diagram for docs/debugging."""
    graph = get_shopping_graph().get_graph()
    return {
        "framework": "LangGraph + LangChain",
        "primary_model": get_candidate_gemini_models()[0],
        "fallback_models": get_candidate_gemini_models()[1:],
        "nodes": list(graph.nodes.keys()),
        "mermaid": graph.draw_mermaid(),
    }
