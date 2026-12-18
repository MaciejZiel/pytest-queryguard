from app.main import app


def test_orders_endpoint():
    with app.test_client() as client:
        response = client.get("/orders-fixed")
    assert response.status_code == 200
    assert len(response.get_json()) == 5
