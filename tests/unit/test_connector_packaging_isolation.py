"""Ensure every desktop connector v1-v13 module imports and executes with zero server-only deps."""
from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_all_connector_modules_import_and_alter_sync_runs_without_server_deps(tmp_path: Path):
    script = textwrap.dedent(
        f"""
        import asyncio
        import importlib.abc
        import sys
        import xml.etree.ElementTree as ET

        FORBIDDEN_ROOTS = {{'sqlalchemy', 'fastapi', 'pydantic', 'redis', 'arq', 'psycopg', 'app.models', 'app.core', 'app.database'}}

        class _ServerDepBlocker(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path, target=None):
                for prefix in FORBIDDEN_ROOTS:
                    if fullname == prefix or fullname.startswith(prefix + '.'):
                        raise ModuleNotFoundError(f'Blocked server-only dependency in desktop connector: {{fullname}}')
                return None

        sys.meta_path.insert(0, _ServerDepBlocker())

        # Import every v1-v13 connector handler module
        import helper.mcp_runtime
        from app.services.tally import (
            tally_alter_sync_codec as codec,
            tally_purchase_history,
            tally_master_actions,
            tally_goods_receipt,
            tally_receipt_link,
            tally_gst_purchase,
            tally_multi_purchase,
            tally_customer_codec,
            tally_count,
            tally_mcp_write_validation,
            tally_sync_protocol,
        )
        from app.services.purchase import purchase_identity

        assert tally_sync_protocol.PROTOCOL_VERSION >= 13

        clean = codec.validate_alter_sync_payload({{'last_master_alter_id': 1, 'last_voucher_alter_id': 2, 'as_of': '2026-12-27'}})
        assert clean['last_master_alter_id'] == 1

        led_node = ET.fromstring(
            '<LEDGER NAME="TimeNet"><GUID>g-timenet</GUID><ALTERID>38</ALTERID>'
            '<PARENT>Sundry Creditors</PARENT><PARTYGSTIN>32AACCT0612L1ZP</PARTYGSTIN></LEDGER>'
        )

        class _FakeConnector:
            async def collection_after_alter_id(self, kind, company, min_alter, *, as_of=None, guid_only=False):
                if kind == 'Group':
                    return [ET.fromstring('<GROUP NAME="Sundry Creditors"><PARENT>Current Liabilities</PARENT></GROUP>')]
                if kind == 'Ledger':
                    return [led_node]
                return []

        jpath = {str(tmp_path / 'sync.sqlite3')!r}
        delta = asyncio.run(codec.execute_alter_sync_delta(_FakeConnector(), 'Philixa Test', 'id-1', {{}}, None, None, jpath))
        assert delta['counts']['ledgers'] == 1
        assert delta['max_master_alter_id'] == 38
        assert len(delta['hashes']) == 1

        page = asyncio.run(codec.execute_alter_sync_delta(_FakeConnector(), 'Philixa Test', 'id-1', {{}}, delta['generation'], 0, jpath))
        assert page['records'][0]['row']['state'] == 'Kerala'
        assert page['records'][0]['row']['is_supplier'] is True

        recon = asyncio.run(codec.execute_alter_guid_reconcile(_FakeConnector(), 'Philixa Test', 'id-1', {{}}, None, None, jpath))
        assert recon['counts']['ledgers'] == 1
        print('ISOLATION_OK')
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "ISOLATION_OK" in proc.stdout
