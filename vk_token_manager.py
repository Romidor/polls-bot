import base64
import hashlib
import json
import logging
import os
import secrets
import threading
import time
from urllib.parse import urlencode

import requests
from flask import Flask, redirect, request

logger = logging.getLogger(__name__)


class VKTokenManager:
    def __init__(self, token_file: str, client_id: str, redirect_uri: str, service_token: str = "", scope: str = "wall groups", admin_secret: str = ""):
        self.token_file = token_file
        self.client_id = str(client_id)
        self.redirect_uri = redirect_uri
        self.service_token = service_token
        self.scope = scope
        self.admin_secret = admin_secret
        self._lock = threading.Lock()
        self._pkce_store = {}

    def _generate_pkce(self):
        verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("utf-8")
        digest = hashlib.sha256(verifier.encode("utf-8")).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("utf-8")
        return verifier, challenge

    def _save_tokens(self, data: dict, device_id: str):
        parent = os.path.dirname(self.token_file)
        if parent:
            os.makedirs(parent, exist_ok=True)

        payload = {
            "access_token": data["access_token"],
            "refresh_token": data["refresh_token"],
            "service_token": self.service_token,
            "device_id": device_id,
            "expires_at": time.time() + data.get("expires_in", 3600) - 300,  # запас 5 минут
        }
        with open(self.token_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        logger.info("Токены VK ID успешно сохранены в %s", self.token_file)

    def get_token(self) -> str:
        """Возвращает актуальный access_token, при необходимости обновляя его."""
        with self._lock:
            if not os.path.exists(self.token_file):
                raise RuntimeError(
                    f"Файл токенов {self.token_file} не найден. "
                    f"Пройдите первичную авторизацию через браузер (/login)."
                )

            with open(self.token_file, "r", encoding="utf-8") as f:
                tokens = json.load(f)

            if time.time() < tokens.get("expires_at", 0):
                return tokens["access_token"]

            logger.info("Срок действия access_token истекает. Обновляем через refresh_token...")
            payload = {
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": self.client_id,
                "device_id": tokens["device_id"],
                "state": secrets.token_urlsafe(32),
            }
            if self.service_token:
                payload["service_token"] = self.service_token

            resp = requests.post(
                "https://id.vk.ru/oauth2/auth",
                data=payload,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=15,
            )
            new_data = resp.json()

            if "access_token" not in new_data:
                raise RuntimeError(f"Ошибка обновления токена VK ID: {new_data}")

            self._save_tokens(new_data, tokens["device_id"])
            return new_data["access_token"]

    def start_auth_server(self, host: str = "0.0.0.0", port: int = 8080):
        """Запускает Flask-сервер в фоновом потоке для приёма редиректа VK ID."""
        app = Flask(__name__)
        # Отключаем лишний спам логов от werkzeug в консоль бота
        logging.getLogger("werkzeug").setLevel(logging.WARNING)

        @app.route("/login")
        def login():
            if self.admin_secret and request.args.get("secret") != self.admin_secret:
                return "Доступ запрещён: неверный secret", 403

            verifier, challenge = self._generate_pkce()
            state = secrets.token_urlsafe(32)
            self._pkce_store[state] = verifier

            params = {
                "response_type": "code",
                "client_id": self.client_id,
                "redirect_uri": self.redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": state,
                "scope": self.scope,
            }
            return redirect(f"https://id.vk.ru/authorize?{urlencode(params)}")

        @app.route("/vk_callback")
        def callback():
            code = request.args.get("code")
            device_id = request.args.get("device_id")
            state = request.args.get("state")

            verifier = self._pkce_store.pop(state, None)
            if not verifier or not code or not device_id:
                return "Ошибка авторизации: неверный state или отсутствуют параметры VK ID", 400

            payload = {
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "client_id": self.client_id,
                "device_id": device_id,
                "redirect_uri": self.redirect_uri,
                "state": state,
            }
            if self.service_token:
                payload["service_token"] = self.service_token

            resp = requests.post(
                "https://id.vk.ru/oauth2/auth",
                data=payload,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=15,
            )
            data = resp.json()

            if "access_token" not in data:
                logger.error("Ошибка обмена кода на токен: %s", data)
                return f"Ошибка VK ID: {data}", 400

            with self._lock:
                self._save_tokens(data, device_id)

            return "✅ Токены успешно получены с IP сервера и сохранены! Вкладку можно закрыть."

        thread = threading.Thread(
            target=lambda: app.run(host=host, port=port, debug=False, use_reloader=False),
            daemon=True,
        )
        thread.start()
        logger.info("Веб-сервер авторизации VK ID запущен на %s:%s", host, port)
