import os
import sys
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from app.database import Base, get_db
from app.main import app
from app.core.config import settings
from app.core.security import get_password_hash
from app.models import User, Category, Product, Cart, Document, DocumentChunk
from app.services.embedding_service import EmbeddingService
from app.services.rag_service import RAGService


@pytest.fixture()
def test_client(monkeypatch):
    # Keep integration tests deterministic and offline by bypassing live Gemini calls
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)

    db = TestingSession()
    admin = User(name="Admin", email="admin@test.com", hashed_password=get_password_hash("admin123"), role="admin")
    buyer = User(name="Buyer", email="buyer@test.com", hashed_password=get_password_hash("buyer123"), role="customer")
    db.add_all([admin, buyer])
    db.flush()
    db.add_all([Cart(user_id=admin.id), Cart(user_id=buyer.id)])

    cat_laptop = Category(name="Laptops", description="Laptop computers")
    db.add(cat_laptop)
    db.flush()

    prod = Product(
        category_id=cat_laptop.id,
        name="ASUS TUF Gaming F15",
        brand="ASUS",
        description="Gaming & machine learning laptop with RTX 3050",
        price=58990.0,
        stock_quantity=5,
        specifications='{"RAM": "16GB", "GPU": "RTX 3050"}',
    )
    prod2 = Product(
        category_id=cat_laptop.id,
        name="Acer Swift Go 14 OLED",
        brand="Acer",
        description="Lightweight OLED coding laptop with Intel Core i5",
        price=57999.0,
        stock_quantity=10,
        specifications='{"RAM": "16GB", "Display": "14-inch OLED"}',
    )
    db.add_all([prod, prod2])

    doc = Document(title="BuySmart Return Policy", document_type="policy", source="returns.md")
    db.add(doc)
    db.flush()
    chunk_text = "Customers can initiate a 7-day return or replacement request from delivery date."
    db.add(
        DocumentChunk(
            document_id=doc.id,
            chunk_text=chunk_text,
            chunk_index=0,
            embedding=EmbeddingService.get_embedding(chunk_text),
        )
    )
    db.commit()
    db.close()

    def override_get_db():
        s = TestingSession()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app)
    yield client
    app.dependency_overrides.clear()


def test_health_and_chat_policy_rag(test_client):
    assert test_client.get("/api/health").status_code == 200

    res = test_client.post("/api/chat/ask", json={"message": "What is the return and replacement policy?"})
    assert res.status_code == 200
    data = res.json()
    assert "7-day return or replacement" in data["reply"]
    assert data["referenced_products"] == []
    assert "BuySmart Return Policy" in data["sources"]


def test_chat_product_rag_no_duplicate_brand(test_client):
    res = test_client.post("/api/chat/ask", json={"message": "I need a laptop under 60000 for ML"})
    assert res.status_code == 200
    data = res.json()
    assert data["intent"] == "product_search"
    assert data["detected_budget"] == 60000.0
    assert len(data["referenced_products"]) >= 1
    assert "[ASUS ASUS" not in data["reply"]
    assert "[ASUS TUF Gaming F15](#product-1)" in data["reply"]
    assert data["graph_steps"] == [
        "classify_intent",
        "retrieve_products",
        "retrieve_policy_chunks",
        "generate_response",
        "validate_grounding",
    ]


def test_langgraph_conversation_and_off_topic_no_product_spam(test_client):
    for msg, expected_intent in [
        ("hi", "greeting"),
        ("how are you", "small_talk"),
        ("thanks", "small_talk"),
        ("bye", "small_talk"),
        ("who are you", "small_talk"),
        ("what is the weather in Delhi?", "off_topic"),
        ("tell me a joke", "off_topic"),
    ]:
        res = test_client.post("/api/chat/ask", json={"message": msg})
        assert res.status_code == 200, msg
        data = res.json()
        assert data["intent"] == expected_intent, f"{msg} -> {data['intent']}"
        assert data["referenced_products"] == [], f"{msg} returned products!"
        assert data["graph_steps"] == ["classify_intent", "handle_conversation", "validate_grounding"]


def test_langgraph_compare_offers_catalog_budget_and_orders(test_client):
    # Graph inspection endpoint
    graph_res = test_client.get("/api/chat/graph")
    assert graph_res.status_code == 200
    g_data = graph_res.json()
    assert "classify_intent" in g_data["nodes"]
    assert "validate_grounding" in g_data["nodes"]
    assert "graph" in g_data["mermaid"].lower() or "flowchart" in g_data["mermaid"].lower()

    # Comparison route
    cmp_res = test_client.post("/api/chat/ask", json={"message": "Compare ASUS TUF Gaming F15 vs Acer Swift Go 14 OLED"})
    assert cmp_res.status_code == 200
    cmp_data = cmp_res.json()
    assert cmp_data["intent"] == "compare"
    assert len(cmp_data["referenced_products"]) == 2
    assert "|" in cmp_data["reply"]
    assert "retrieve_comparison" in cmp_data["graph_steps"]

    # Offers route
    off_res = test_client.post("/api/chat/ask", json={"message": "What coupon codes or offers do you have?"})
    assert off_res.status_code == 200
    assert off_res.json()["intent"] == "offers"
    assert "BUYSMART10" in off_res.json()["reply"]

    # Catalog overview route
    cat_res = test_client.post("/api/chat/ask", json={"message": "What categories do you sell?"})
    assert cat_res.status_code == 200
    assert cat_res.json()["intent"] == "catalog_overview"
    assert "Laptops" in cat_res.json()["reply"]

    # Impossible budget returns honest note with zero unrelated items
    low_res = test_client.post("/api/chat/ask", json={"message": "Suggest a laptop under 5000"})
    assert low_res.status_code == 200
    low_data = low_res.json()
    assert low_data["referenced_products"] == []
    assert "5,000" in low_data["reply"]

    # Unauthenticated order query prompts login
    guest_ord = test_client.post("/api/chat/ask", json={"message": "Where is my order?"})
    assert guest_ord.status_code == 200
    assert guest_ord.json()["intent"] == "order_status"
    assert "sign in" in guest_ord.json()["reply"].lower()

    # Authenticated order query returns real order
    buyer_tok = test_client.post("/api/auth/login", json={"email": "buyer@test.com", "password": "buyer123"}).json()["access_token"]
    headers = {"Authorization": f"Bearer {buyer_tok}"}
    assert test_client.post("/api/cart/add", json={"product_id": 1, "quantity": 1}, headers=headers).status_code == 200
    checkout = test_client.post("/api/orders/checkout", headers=headers)
    assert checkout.status_code == 201
    order_id = checkout.json()["id"]

    auth_ord = test_client.post("/api/chat/ask", json={"message": "Show my recent orders"}, headers=headers)
    assert auth_ord.status_code == 200
    assert auth_ord.json()["intent"] == "order_status"
    assert f"Order #{order_id}" in auth_ord.json()["reply"]

    # Whitespace-only input rejected cleanly
    assert test_client.post("/api/chat/ask", json={"message": "   "}).status_code == 422


def test_validate_grounding_strips_hallucinated_product_links():
    from app.services.shopping_graph import validate_grounding_node

    state = {
        "draft_reply": "Try [ASUS ASUS TUF Gaming F15](#product-1) or [Fake Phone X](#product-999).",
        "matched_products": [{"id": 1, "name": "ASUS TUF Gaming F15"}],
        "sources": ["Catalog", "Catalog"],
        "graph_steps": [],
    }
    out = validate_grounding_node(state, {})
    assert "[ASUS TUF Gaming F15](#product-1)" in out["final_reply"]
    assert "#product-999" not in out["final_reply"]
    assert "**Fake Phone X**" in out["final_reply"]
    assert out["sources"] == ["Catalog"]


def test_clear_cart_and_chat_session_auth(test_client):
    login_res = test_client.post("/api/auth/login", json={"email": "buyer@test.com", "password": "buyer123"})
    assert login_res.status_code == 200
    token = login_res.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # Clear cart even when empty must return 200
    assert test_client.delete("/api/cart/clear", headers=headers).status_code == 200

    # Authenticated chat session must NOT be readable by anonymous caller
    chat_res = test_client.post("/api/chat/ask", json={"message": "laptop under 60000"}, headers=headers)
    assert chat_res.status_code == 200
    session_id = chat_res.json()["session_id"]

    anon_get = test_client.get(f"/api/chat/sessions/{session_id}")
    assert anon_get.status_code == 403
    owner_get = test_client.get(f"/api/chat/sessions/{session_id}", headers=headers)
    assert owner_get.status_code == 200


def test_admin_delete_invoiced_product_returns_conflict(test_client):
    buyer_tok = test_client.post("/api/auth/login", json={"email": "buyer@test.com", "password": "buyer123"}).json()["access_token"]
    admin_tok = test_client.post("/api/auth/login", json={"email": "admin@test.com", "password": "admin123"}).json()["access_token"]

    assert test_client.post("/api/cart/add", json={"product_id": 1, "quantity": 1}, headers={"Authorization": f"Bearer {buyer_tok}"}).status_code == 200
    assert test_client.post("/api/orders/checkout", headers={"Authorization": f"Bearer {buyer_tok}"}).status_code == 201

    del_res = test_client.delete("/api/admin/products/1", headers={"Authorization": f"Bearer {admin_tok}"})
    assert del_res.status_code == 409


def test_langchain_chat_chain_invoked_when_key_configured(monkeypatch):
    from langchain_core.messages import AIMessage
    from langchain_core.runnables import RunnableLambda
    from app.services.shopping_graph import get_candidate_gemini_models

    monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-fake-key")
    monkeypatch.setattr(settings, "GEMINI_MODEL", "gemini-2.5-flash")
    # Retired model must be skipped automatically
    assert "gemini-2.5-flash" not in get_candidate_gemini_models()
    assert get_candidate_gemini_models()[0] == "gemini-3.5-flash-lite"

    monkeypatch.setattr(settings, "GEMINI_MODEL", "gemini-3.5-flash-lite")

    captured = {}

    def fake_llm_factory(**kwargs):
        captured["kwargs"] = kwargs

        def _respond(prompt_value):
            captured["messages"] = prompt_value.to_messages()
            return AIMessage(content="Grounded LangChain reply for [ASUS TUF Gaming F15](#product-1)")

        return RunnableLambda(_respond)

    import langchain_google_genai
    monkeypatch.setattr(langchain_google_genai, "ChatGoogleGenerativeAI", fake_llm_factory)

    reply = RAGService.call_gemini_llm(
        "Recommend a laptop",
        system_prompt="Be grounded",
        history=[("user", "Hi"), ("assistant", "Hello!")],
    )
    assert reply == "Grounded LangChain reply for [ASUS TUF Gaming F15](#product-1)"
    assert captured["kwargs"]["model"] == "gemini-3.5-flash-lite"
    assert captured["kwargs"]["transport"] == "rest"
    assert captured["kwargs"]["google_api_key"] == "test-fake-key"
    assert len(captured["messages"]) == 4  # system + 2 history turns + human

