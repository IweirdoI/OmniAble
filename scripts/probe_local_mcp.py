"""Run the bundled trusted MCP sample with ephemeral keys and isolated data."""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.agent.actions import ActionContext, dispatch_action, get_action
from src.agent.local_mcp import LocalMCPProvider, PROTOCOL_VERSION
from src.agent.plugin_host import PluginHost
from src.plugin_package import TrustStore, pack_plugin
from src.plugin_package.trust import TrustedKey


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-trusted-local", action="store_true",
                        help="explicitly approve only the bundled audited stdio sample")
    args = parser.parse_args()
    if not args.allow_trusted_local:
        parser.error("Requires --allow-trusted-local; production plugin execution stays disabled.")
    with tempfile.TemporaryDirectory(prefix="omni-mcp-probe-") as directory:
        target = Path(directory)
        private = Ed25519PrivateKey.generate()
        key = target / "ephemeral.pem"
        key.write_bytes(private.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        trust = TrustStore({"local-mcp-dev": TrustedKey("local-mcp-dev", "ed25519",
            private.public_key(), "ephemeral local probe")}, set())
        package = pack_plugin(ROOT / "plugins/samples/local-mcp", key, target / "sample.mko")
        host = PluginHost(project_root=str(target / "host"), trust_store=trust,
                          allow_trusted_stdio=True)
        try:
            installed = host.install(package)
            entry = host.plugins_dir / installed["plugin_id"] / installed["version"] / "payload/server.py"
            provider = LocalMCPProvider(host, package, [sys.executable, "-I", str(entry)],
                                        allowed_actions=frozenset({"echo"}))
            names = provider.start()
            result = dispatch_action(names[0], {"text": "虚构离线练习"}, ActionContext(tools_enabled=True))
            assert result == (True, "虚构离线练习", None), result
            process = provider._process
            workdir = Path(provider._directory.name)
            host.set_enabled(installed["plugin_id"], False)
            assert get_action(names[0]) is None and process.poll() is not None
            assert not workdir.exists()
            print(json.dumps({"ok": True, "protocol": PROTOCOL_VERSION,
                "signed_package_verified": True, "discovered": names,
                "unicode_dispatch_passed": True, "disable_removed_actions": True,
                "process_stopped": True, "temporary_workdir_removed": True,
                "network_or_model_required": False}, ensure_ascii=True, indent=2))
        finally:
            host.close()


if __name__ == "__main__":
    main()
