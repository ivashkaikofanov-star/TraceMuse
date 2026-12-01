import json
import shutil
import socket
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest
from fastapi.testclient import TestClient

from app import deepseek
from app.config import settings
from app.db import init_db
from app.main import app


def test_legacy_profile_migrates_without_overwriting_external_provider(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'database_path', str(tmp_path / 'local.sqlite3'))
    init_db()
    deepseek.save_key('test-old-gateway-key', 'mai')
    deepseek._write_settings('active', 'deepseek')
    deepseek.configure_provider('custom', model='other-model', base_url='https://other.example.org/v1',
                                label=None, json_mode=None, api_key='test-other-key')
    monkeypatch.setenv('AI_PROVIDER', 'mai')
    deepseek.migrate_legacy_profile()
    assert deepseek.active_provider() == 'external_legacy'
    assert deepseek.connection_settings('external_legacy')['base_url'] == deepseek.LEGACY_API_URL
    assert deepseek.connection_settings('external_legacy')['model'] == settings.mai_model
    assert deepseek._key('external_legacy') == 'test-old-gateway-key'
    assert deepseek._key('mai') == 'test-old-gateway-key'
    assert deepseek._key('custom') == 'test-other-key'
    assert deepseek._key('deepseek') != 'test-old-gateway-key'
    monkeypatch.delenv('AI_PROVIDER')
    assert deepseek.active_provider() == 'deepseek'


def test_model_catalog_preserves_ids_and_denies_non_chat(monkeypatch):
    def response(key, path, *, provider, config):
        assert path == '/models' and provider == 'deepseek'
        return {'data': [
            {'id': 'DeepSeek-V4-Flash', 'name': 'DeepSeek V4 Flash', 'mode': 'chat'},
            {'id': 'deepseek-v4.1-flash'},
            {'id': 'embed-v1', 'mode': 'embedding'},
        ]}
    monkeypatch.setattr(deepseek, '_request', response)
    monkeypatch.setattr(deepseek, '_credentials', lambda _: 'fixture')
    catalog = deepseek.list_models('deepseek')
    assert catalog['models'] == ['DeepSeek-V4-Flash', 'deepseek-v4.1-flash']
    assert catalog['options'][0]['label'] == 'DeepSeek V4 Flash'


def test_mai_owner_profile_persists_through_restart_and_drives_model_planning(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'database_path', str(tmp_path / 'test.sqlite3'))
    monkeypatch.setattr(settings, 'ai_provider', 'mai')  # prior .env, without a process override
    monkeypatch.setattr(settings, 'mai_tls_verify', True)
    monkeypatch.delenv('AI_PROVIDER', raising=False)
    key, model = 'fixture-mai-key', 'deepseek-v4.1-flash'
    calls = []

    def provider(secret, path, data=None, *, provider, config):
        assert secret == key and provider == 'custom' and config['base_url'] == deepseek.LEGACY_API_URL
        assert config['tls_compatibility'] and config['model'] == model
        calls.append(path)
        if path == '/models':
            return {'data': [{'id': model, 'mode': 'chat'}, {'id': 'embedding', 'mode': 'embedding'}]}
        assert data['model'] == model
        request = json.loads(data['messages'][-1]['content'])
        content = {'trace_muse': True} if request.get('test') else {
            'queries': [{'id': 'I1', 'terms': [request['images'][0]['metadata'][0]['author_hint'] + ' forest']}]}
        return {'choices': [{'message': {'content': json.dumps(content)}}]}

    monkeypatch.setattr(deepseek, '_request', provider)
    with TestClient(app, base_url='http://127.0.0.1', client=('203.0.113.20', 5000)) as external:
        assert external.put('/api/settings/custom', json={'base_url': deepseek.LEGACY_API_URL,
                                                         'tls_compatibility': True}).status_code == 403
    with TestClient(app, base_url='http://127.0.0.1', client=('127.0.0.1', 5000)) as local:
        assert not local.get('/api/settings').json()['provider_override']
        assert local.put('/api/settings/custom', json={'base_url': 'https://elsewhere.example.org/v1',
                                                       'tls_compatibility': True}).status_code == 422
        response = local.put('/api/settings/custom', json={'base_url': deepseek.LEGACY_API_URL, 'model': model,
                                                            'api_key': key, 'tls_compatibility': True})
        assert response.is_success and key not in response.text
        assert local.post('/api/settings/custom/models').json()['models'] == [model]
        assert local.post('/api/settings/custom/test').json()['status'] == 'ok'
        assert local.put('/api/settings/custom', json={'label': 'МАИ'}).is_success
    with TestClient(app, base_url='http://127.0.0.1', client=('127.0.0.1', 5000)) as restarted:
        assert restarted.put('/api/settings/active', json={'provider': 'deepseek'}).json()['active_provider'] == 'deepseek'
        assert restarted.put('/api/settings/active', json={'provider': 'custom'}).json()['active_provider'] == 'custom'
        config = restarted.get('/api/settings').json()['ai']
        assert config['has_key'] and config['tls_compatibility'] and config['model'] == model
        result = deepseek.plan_image_searches([{'id': 'I1', 'metadata': [{'author_hint': 'Alice'}]}], 'commercial')
        assert result['provider'] == 'custom' and result['queries']['I1']['source'] == 'Alice forest'
    assert calls == ['/models', '/chat/completions', '/chat/completions']


@pytest.mark.skipif(not shutil.which('openssl'), reason='OpenSSL executable required for an ephemeral TLS server')
def test_actual_tls_transport_requires_trust_or_scoped_owner_override(monkeypatch, tmp_path):
    certificate = tmp_path / 'certificate.pem'
    private_key = tmp_path / 'key.pem'
    host = 'api-ai.mai.ru'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                    '-subj', f'/CN={host}', '-addext', f'subjectAltName=DNS:{host}',
                    '-keyout', str(private_key), '-out', str(certificate)],
                   capture_output=True, check=True, timeout=20)
    requests = []
    sni = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers.get('Authorization')))
            if self.path.endswith('redirect'):
                self.send_response(302)
                self.send_header('Location', 'https://other.example.org/v1/models')
                self.end_headers()
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({'data': []}).encode())

        def log_message(self, *_):
            pass

    with HTTPServer(('127.0.0.1', 0), Handler) as server:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certificate, private_key)
        ctx.set_servername_callback(lambda _socket, name, _context: sni.append(name))
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original_connect = socket.create_connection
        monkeypatch.setattr(deepseek, '_addresses', lambda name, _: ['127.0.0.1'] if name == host else [])
        monkeypatch.setattr(deepseek.socket, 'create_connection',
                            lambda address, timeout: original_connect((address[0], port), timeout))
        monkeypatch.setattr(settings, 'app_env', 'local')
        monkeypatch.setattr(settings, 'mai_tls_verify', True)
        monkeypatch.setattr(settings, 'external_api_ca_file', '')
        config = {'base_url': deepseek.LEGACY_API_URL, 'label': 'External'}
        try:
            with pytest.raises(deepseek.ProviderError) as error:
                deepseek._request('fixture', '/models', provider='custom', config=config)
            assert error.value.code == 'certificate'
            assert not requests
            monkeypatch.setattr(settings, 'external_api_ca_file', str(certificate))
            assert deepseek._request('fixture', '/models', provider='custom', config=config) == {'data': []}
            monkeypatch.setattr(settings, 'external_api_ca_file', '')
            monkeypatch.setattr(settings, 'mai_tls_verify', False)
            assert deepseek._request('fixture', '/models', provider='custom', config=config) == {'data': []}
            assert deepseek._ssl_context('https://other.example.org/v1').verify_mode == ssl.CERT_REQUIRED
            with pytest.raises(deepseek.ProviderError) as error:
                deepseek._request('fixture', '/redirect', provider='custom', config=config)
            assert error.value.status == 302
            monkeypatch.setattr(settings, 'app_env', 'production')
            with pytest.raises(deepseek.ProviderError) as error:
                deepseek._request('fixture', '/models', provider='custom', config=config)
            assert error.value.code == 'certificate'
            assert sni and set(sni) == {host}
            assert requests == [('/v1/models', 'Bearer fixture'), ('/v1/models', 'Bearer fixture'),
                                ('/v1/redirect', 'Bearer fixture')]
        finally:
            server.shutdown()
            thread.join(timeout=3)
