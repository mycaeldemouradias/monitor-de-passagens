import pytest


@pytest.fixture(autouse=True)
def sem_envio_real(monkeypatch):
    """Os testes nunca usam as chaves reais do .env: sem isso, um teste que roda o monitor inteiro depois
    das 7h mandava o resumo diário de teste ("t1 — REC → GRU") para o Telegram de verdade (28/11/2026)."""
    import dotenv

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)
    for nome in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "CALLMEBOT_PHONE", "CALLMEBOT_APIKEY", "SERPAPI_KEY",
                 "MONITOR_CHAVE", "PAGINA_SENHA"):
        monkeypatch.delenv(nome, raising=False)
