import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from pydantic import SecretStr
from pypdf import PdfReader

from app import deepseek
from app.config import Settings
from app.report import render_pdf


class DeepSeekTests(unittest.TestCase):
    def mock_client(self, handler, base_url=deepseek.PROVIDERS["deepseek"][1]):
        return httpx.Client(
            base_url=base_url, transport=httpx.MockTransport(handler),
            follow_redirects=False,
        )

    def test_key_is_local_and_removable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "secrets" / "deepseek"
            with patch.object(deepseek, "_key_path", return_value=path), patch.object(
                deepseek.settings, "deepseek_api_key", SecretStr("")
            ):
                self.assertFalse(deepseek.is_configured())
                deepseek.save_key("  sk-test-key  ")
                self.assertTrue(deepseek.is_configured())
                self.assertEqual(deepseek._key(), "sk-test-key")
                if os.name == "nt":
                    self.assertNotIn(b"sk-test-key", path.read_bytes())
                else:
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                deepseek.save_key("")
                self.assertEqual(path.read_bytes(), b"")
                self.assertFalse(deepseek.is_configured())

    def test_disabled_analysis_makes_no_request(self):
        with patch.object(deepseek, "_client") as client:
            result = deepseek.analyze({}, {}, {}, False)
            self.assertEqual(result["status"], "disabled")
            client.assert_not_called()

    def test_missing_key_makes_no_request(self):
        with patch.object(deepseek, "_key", return_value=""), patch.object(deepseek, "_client") as client:
            self.assertEqual(deepseek.analyze({}, {}, {}, True)["status"], "not_configured")
            self.assertEqual(deepseek.test_connection()["status"], "not_configured")
            client.assert_not_called()


    def test_legacy_custom_connection_has_an_origin_bound_key(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            deepseek, "settings", Settings(_env_file=None, ai_provider="mai", mai_api_key=SecretStr("legacy-key"))
        ), patch.object(deepseek, "database_path", return_value=Path(directory) / "test.sqlite3"):
            self.assertEqual(deepseek.active_provider(), "custom")
            self.assertEqual(deepseek._key("custom"), "legacy-key")
            self.assertEqual(deepseek._key("custom", base_url="https://unrelated.example.org/v1"), "")


    def test_tls_and_redirects_for_legacy_custom_connection(self):
        settings = Settings(_env_file=None, ai_provider="mai", mai_tls_verify=False)
        with patch.object(deepseek, "settings", settings), patch("app.deepseek.httpx.Client") as client:
            deepseek._client("custom")
            self.assertEqual(client.call_args.kwargs["base_url"], deepseek.LEGACY_API_URL)
            self.assertTrue(client.call_args.kwargs["verify"])
            self.assertFalse(client.call_args.kwargs["follow_redirects"])

    def test_flash_catalog_accepts_default_and_legacy_settings(self):
        def provider(request):
            self.assertEqual(str(request.url), "https://api.deepseek.com/models")
            self.assertEqual(request.headers["authorization"], "Bearer sk-test-key")
            return httpx.Response(200, json={"data": [{"id": "deepseek-flash"}, {"id": "deepseek-v4-pro"}]})

        for model in (None, "deepseek-v4-flash", "deepseek-v4-flash-vision-exp", "deepseek-v4-pro"):
            with self.subTest(model=model), patch.dict(os.environ, {}, clear=True):
                if model:
                    os.environ["DEEPSEEK_MODEL"] = model
                with patch.object(deepseek, "settings", Settings(_env_file=None)), patch.object(
                    deepseek, "_key", return_value="sk-test-key"
                ), patch.object(deepseek, "_client", return_value=self.mock_client(provider)):
                    expected = "deepseek-v4-pro" if model == "deepseek-v4-pro" else "deepseek-flash"
                    self.assertEqual(deepseek.settings.deepseek_model, expected)
                    self.assertEqual(deepseek.list_models("deepseek")["status"], "ok")

    def test_provider_authentication_error_does_not_echo_the_body(self):
        def provider(_request):
            return httpx.Response(401, json={"error": {"message": "do not disclose sk-test-key"}})

        with patch.object(deepseek, "_key", return_value="sk-test-key"), patch.object(
            deepseek, "_client", return_value=self.mock_client(provider)
        ):
            result = deepseek.test_connection()
            self.assertEqual(result["status"], "error")
            self.assertNotIn("sk-test-key", str(result))

    def test_analysis_only_preserves_observations_with_literal_evidence(self):
        def provider(request):
            self.assertEqual(str(request.url), "https://api.deepseek.com/chat/completions")
            self.assertEqual(request.headers["authorization"], "Bearer sk-test-key")
            body = json.loads(request.content)
            self.assertEqual(body["model"], "deepseek-flash")
            self.assertEqual(body["response_format"], {"type": "json_object"})
            self.assertNotIn("unshared-filename.docx", str(body))
            self.assertNotIn("unshared-exif", str(body))
            record = json.loads(body["messages"][1]["content"])[0]
            self.assertEqual(record["value"], "Автор на титульном листе: Иван")
            answer = {
                "observations": [
                    {
                        "evidence_id": record["id"], "quote": "на титульном листе",
                        "finding": "В тексте упоминается автор.",
                        "action": "Уточните правообладателя у автора.",
                    },
                    {
                        "evidence_id": record["id"], "quote": "Несуществующая цитата",
                        "finding": "Лицензия найдена.", "action": "Используйте.",
                    },
                    {
                        "evidence_id": record["id"], "quote": "на титульном листе",
                        "finding": "Пример: https://example.org", "action": "Откройте ссылку.",
                    },
                ],
            }
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}]})

        with patch.object(deepseek, "settings", Settings(_env_file=None, deepseek_model="deepseek-v4-flash")), patch.object(
            deepseek, "_key", return_value="sk-test-key"
        ), patch.object(
            deepseek, "_client", return_value=self.mock_client(provider)
        ):
            result = deepseek.analyze({
                "filename": "unshared-filename.docx",
                "metadata": {"camera": "unshared-exif"},
                "text": "Автор на титульном листе: Иван",
            }, {}, {}, True)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["observations"]), 1)
        self.assertIn("на титульном листе", result["observations"][0])


class ReportTests(unittest.TestCase):

    def test_pdf_contains_only_one_link_per_confirmed_card_and_orders_files(self):
        confirmed = {
            "id": "I1", "locations": ["Слайд 1 · изображение 2 · справа, снизу"], "credit": "Автор · https://creativecommons.org/licenses/by/4.0/",
            "source": {"url": "https://example.org/file?a=1&b=2", "match_kind": "bytes", "license_source": "Автор",
                       "license": {"kind": "cc_by", "name": "CC BY 4.0"}},
            "rights": {"action": "credit", "category": "cc_by", "detail": "Добавьте подпись."},
        }
        unknown = {"locations": ["Слайд 2"], "web_matches": [{"url": "https://pinterest.com/unrelated"}]}
        failed = {"locations": ["Слайд 3"], "search_status": "failed"}
        def audit(filename, items):
            return {"filename": filename, "result": {"image_review": {"items": items}}}
        document = PdfReader(io.BytesIO(render_pdf([
            audit("Курсовой проект.pptx", [failed, unknown, confirmed]),
            audit("Изображение.png", [unknown]),
        ])))
        text = "\n".join(page.extract_text() for page in document.pages)
        for phrase in ("Курсовой проект", "CC BY 4.0", "Действие:", "Справа внизу",
                       "Источник лицензии: Не найден.", "Поиск не удалось осуществить."):
            self.assertIn(phrase, text)
        self.assertLess(text.index("Слайд 1"), text.index("Слайд 2"))
        self.assertLess(text.index("Курсовой проект"), text.index("Изображение"))
        self.assertNotIn(".pptx", text)
        self.assertNotIn("pinterest", text)
        urls = [annotation.get_object().get("/A", {}).get("/URI")
                for page in document.pages for annotation in page.get("/Annots", [])]
        self.assertEqual(urls, ["https://example.org/file?a=1&b=2"])


if __name__ == "__main__":
    unittest.main()


def test_native_protocols_and_structured_generation(monkeypatch):
    cases = {
        'gemini': ('/v1beta/models/test-model:generateContent', 'x-goog-api-key',
                   {'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': '{"trace_muse":true}'}]}}]}),
        'anthropic': ('/v1/messages', 'x-api-key',
                      {'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': '{"trace_muse":true}'}]}),
    }
    for provider, (path, auth, payload) in cases.items():
        def handler(request):
            assert request.method == 'POST' and request.url.path == path
            assert request.headers[auth] == 'fixture-key'
            assert 'authorization' not in request.headers
            body = json.loads(request.content)
            if provider == 'gemini':
                assert body['generationConfig']['responseMimeType'] == 'application/json'
                assert 'contents' in body
            else:
                assert request.headers['anthropic-version'] == '2023-06-01'
                assert body['max_tokens'] == 256
            return httpx.Response(200, json=payload)

        config = deepseek.connection_settings(provider) | {'model': 'test-model'}
        monkeypatch.setattr(deepseek, '_client', lambda _provider, _config: httpx.Client(
            base_url=config['base_url'], transport=httpx.MockTransport(handler),
        ))
        assert deepseek._generation('fixture-key', config, 'Return JSON', {}, max_tokens=256) == {'trace_muse': True}


def test_json_fences_empty_and_truncated_answers(monkeypatch):
    import pytest

    config = deepseek.connection_settings('openai')
    answer = {'choices': [{'message': {'content': '```json\n{"observations": []}\n```'}, 'finish_reason': 'stop'}]}
    monkeypatch.setattr(deepseek, '_request', lambda *_, **__: answer)
    assert deepseek._generation('test', config, 'Return JSON', []) == {'observations': []}
    answer['choices'][0]['finish_reason'] = 'length'
    with pytest.raises(deepseek.ProviderError, match='лимиту выходных токенов'):
        deepseek._generation('test', config, 'Return JSON', [])
    answer['choices'][0]['finish_reason'] = 'stop'
    answer['choices'][0]['message']['content'] = ''
    with pytest.raises(deepseek.ProviderError, match='пустой ответ'):
        deepseek._generation('test', config, 'Return JSON', [])
    answer['choices'][0]['message']['content'] = '<html>Gateway error</html>'
    with pytest.raises(deepseek.ProviderError, match='некорректный JSON'):
        deepseek._generation('test', config, 'Return JSON', [])


def test_custom_endpoint_and_ollama_scope():
    import pytest

    for invalid in ('http://example.org/v1', 'https://127.0.0.1/v1', 'https://example.org/../v1',
                    'https://user@example.org/v1', 'https://example.org/v1?api_key=example'):
        with pytest.raises(ValueError):
            deepseek._validated_base('custom', invalid)
    with pytest.raises(ValueError):
        deepseek._validated_base('ollama', 'http://192.168.1.2:11434')
    assert deepseek._validated_base('ollama', 'http://localhost:11434/v1') == 'http://127.0.0.1:11434'
