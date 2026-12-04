"""Isolated HTTP fixture for frontend tests. No real LLM/embedding performance claims.

Run from repository root: .venv/Scripts/python frontend/tests/serve_api.py
All generated fixtures/state stay in ignored tmp/frontend-ingestion-* directories.
The chat endpoint uses a local synthetic streaming model only; it never calls an
external model service.
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ['OS_AGENT_MEMORY_BACKEND'] = 'memory'
os.environ['OS_AGENT_EMBEDDING_BACKEND'] = 'hash'

from src.common.config import load_default_config

(ROOT / 'tmp').mkdir(exist_ok=True)
out = Path(tempfile.mkdtemp(prefix='frontend-ingestion-', dir=ROOT / 'tmp'))
os.environ['OS_AGENT_SESSIONS_DB'] = str(out / 'sessions.db')
os.environ['OS_AGENT_RUNS_DB'] = str(out / 'runs.db')
os.environ['OS_AGENT_TASKS_DB'] = str(out / 'tasks.db')
# TASK-021 browser evidence: read-only action buttons share the model catalog.
# TASK-031 browser evidence: isolated scheduler DB; the host loop starts with
# the app and fires due tasks in this fixture only.
os.environ['OS_AGENT_SCHEDULER_DB'] = str(out / 'scheduler.db')
# TASK-031 needs the shared action catalog and a writable workspace for the
# waiting-confirmation browser scenario.
os.environ['AGENT_ENABLE_WORKSPACE'] = '1'
os.environ['AGENT_ENABLE_TOOLS'] = '1'
os.environ['AGENT_EXEC_CWD'] = str(out)
# The three suites share one loopback IP and burst above the production
# limit. Rate limiting is covered separately by the API tests.
os.environ['API_RATE_LIMIT_MAX'] = '1000'
cfg = load_default_config()
cfg['storage']['staging_sqlite'] = str(out / 'staging.db')
cfg['storage']['staging_auto_purge_interval_seconds'] = 0
cfg['preference']['storage_dir'] = str(out / 'preferences')
cfg['preference']['use_llm'] = False
cfg['preference']['allow_rules'] = True
cfg['ingestion']['vision'] = 'off'
cfg['semantic_detection'] = {'enabled': False}
cfg['index_path'] = str(out / 'security.json')

from tests.test_ingestion_files import _docx_bytes, _pdf_bytes, _png_bytes

(out / 'guide.docx').write_bytes(_docx_bytes('麒麟系统安装依赖失败时，先检查网络，再切换清华镜像重试。'))
(out / 'guide.pdf').write_bytes(_pdf_bytes('Kylin Python installation guide: use pip with a mirror after a timeout.'))
(out / 'blank.png').write_bytes(_png_bytes())
print(f'FIXTURE_DIR={out}', flush=True)

from api.server import app
import uvicorn


class SyntheticModel:
    """Small streaming model so the browser recall step never calls a real LLM."""

    tools_enabled = False
    timeout = 5
    context_window_tokens = 32768

    def __init__(self, context_window_tokens=32768, **_kwargs):
        self.context_window_tokens = context_window_tokens

    def complete_stream(self, messages, tools=None, timeout=None):
        yield {"kind": "token", "text": "已根据记忆整理回答。"}
        yield {"kind": "message", "message": {"content": "已根据记忆整理回答。"}}


# MemoryAgent resolves ChatModel from src.agent.service at request time.
import api.server as server
import src.agent.service as service
import api.workspace as workspace_api

server.ChatModel = SyntheticModel
service.ChatModel = SyntheticModel
# 浏览器动作套件模拟“已验证宿主”；生产依赖不放宽，缺凭据仍必须 401。
server.app.dependency_overrides[workspace_api.require_action_host] = lambda: None

uvicorn.run(app, host='127.0.0.1', port=18086, log_level='warning')
