"""Offline consumer setup. No network, key collection, or secret persistence."""
import json
import os
from pathlib import Path
from transport import Failure

API_KEYS_URL = 'https://platform.openai.com/api-keys'
CONSENT_VERSION = 1


def codex_home():
    return Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex').expanduser()


def consent_path():
    # This nonsecret user state never belongs in a workspace/repository.
    if os.name == 'nt':
        base = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData/Local')
    else:
        base = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
    return base / 'codex-ultrafast' / 'own-api-consent.json'


def check():
    present = bool(os.environ.get('OPENAI_API_KEY'))
    acknowledged = False
    try:
        state = json.loads(consent_path().read_text(encoding='utf-8'))
        acknowledged = state == {'version': CONSENT_VERSION, 'own_api_key_and_billing': True}
    except (OSError, ValueError):
        pass
    return {'network_used': False, 'key_present': present,
            'own_key_and_billing_acknowledged': acknowledged, 'ready': present and acknowledged,
            'api_keys_url': API_KEYS_URL,
            'guidance': 'Create a key in your own OpenAI project or link your existing OPENAI_API_KEY locally. Never paste it in chat or pass it as a command argument. API usage is billed to your account separately from Codex.'}


def acknowledge():
    if not os.environ.get('OPENAI_API_KEY'):
        raise Failure('Set your own OPENAI_API_KEY locally before acknowledging setup')
    marker = consent_path()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({'version': CONSENT_VERSION, 'own_api_key_and_billing': True}) + '\n', encoding='utf-8')
    return check()


def require_setup():
    if not check()['ready']:
        raise Failure('Own-key setup required: run setup-check, link your own OPENAI_API_KEY locally, then explicitly acknowledge your own API billing with setup-acknowledge --own-key-and-billing')
