"""v3.20.5: токены API — повторный показ (reveal) и перевыпуск (reissue).

Баг-контекст: окно «Токен создан» лежало внутри article.card; transform на
hover карточки делал её containing block'ом для position:fixed, и модалка
«прыгала» в границы плашки. Теперь она рендерится после </main>.
"""
import json


def _create(client, name="Haze виджет"):
    r = client.post("/api/profile/tokens",
                    data={"name": name, "scopes": json.dumps(["honey:balance"])})
    assert r.status_code == 200
    return r.json()["id"], r.json()["token"]


def test_reveal_returns_same_token_any_times(client):
    """Токен можно показать повторно неограниченное число раз."""
    token_id, token_value = _create(client)
    for _ in range(3):
        r = client.post("/api/profile/tokens/reveal", data={"id": token_id})
        assert r.status_code == 200
        assert r.json()["token"] == token_value
    # в списке токенов по-прежнему нет самих токенов — только через reveal
    r = client.get("/api/profile/tokens")
    assert all("token" not in t for t in r.json()["tokens"])
    client.post("/api/profile/tokens/revoke", data={"id": token_id})


def test_reissue_keeps_name_and_scopes_and_kills_old(client):
    """Перевыпуск: старый токен отзывается, новый — с теми же именем и правами."""
    old_id, old_value = _create(client, "Скрипт")
    r = client.post("/api/profile/tokens/reissue", data={"id": old_id})
    assert r.status_code == 200
    new_id, new_value = r.json()["id"], r.json()["token"]
    assert new_id != old_id and new_value != old_value

    # старый больше не работает, новый работает
    headers_old = {"Authorization": f"Bearer {old_value}"}
    headers_new = {"Authorization": f"Bearer {new_value}"}
    assert client.get("/api/v1/me", headers=headers_old).status_code == 401
    assert client.get("/api/v1/me", headers=headers_new).status_code == 200

    # имя и scopes сохранены, в списке только новый
    tokens = client.get("/api/profile/tokens").json()["tokens"]
    ids = [t["id"] for t in tokens]
    assert new_id in ids and old_id not in ids
    mine = [t for t in tokens if t["id"] == new_id][0]
    assert mine["name"] == "Скрипт" and mine["scopes"] == ["honey:balance"]

    # повторный перевыпуск уже отозванного id — 404
    assert client.post("/api/profile/tokens/reissue", data={"id": old_id}).status_code == 404
    client.post("/api/profile/tokens/revoke", data={"id": new_id})


def test_reveal_revoked_token_asks_for_reissue(client):
    token_id, _ = _create(client)
    client.post("/api/profile/tokens/revoke", data={"id": token_id})
    r = client.post("/api/profile/tokens/reveal", data={"id": token_id})
    assert r.status_code == 404
    assert r.json()["need_reissue"] is True


def test_token_modal_is_outside_cards(client):
    """Модалка токена рендерится после </main> — вне article.card, чей
    transform на hover ломал position:fixed."""
    html = client.get("/profile").text
    assert html.count('id="api-token-modal"') == 1
    assert html.index('id="api-token-modal"') > html.index("</main>")
    assert "apiTokenReissue" in html and "apiTokenReveal" in html
