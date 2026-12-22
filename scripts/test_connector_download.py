"""Installer preflight keeps permissions and streams the existing download URL."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import httpx
from fastapi import FastAPI
from app.api.v1 import routes_tally_bridge as routes
from app.core.auth import get_current_principal


class ConnectorDownload(unittest.IsolatedAsyncioTestCase):
    async def test_head_get_and_role_permissions(self):
        app=FastAPI();app.include_router(routes.router)
        app.dependency_overrides[get_current_principal]=lambda:SimpleNamespace(role='owner')
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'fixture.exe';path.write_bytes(b'MZ synthetic installer fixture')
            with patch.object(routes,'installer_path',return_value=path):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
                    head=await client.head('/integrations/tally/helper/download')
                    self.assertEqual(head.status_code,200)
                    self.assertEqual(head.content,b'')
                    self.assertEqual(int(head.headers['content-length']),path.stat().st_size)
                    self.assertIn('PhilixaTallyConnectorSetup.exe',head.headers['content-disposition'])
                    get=await client.get('/integrations/tally/helper/download')
                    self.assertEqual(get.content,path.read_bytes())
                    app.dependency_overrides[get_current_principal]=lambda:SimpleNamespace(role='member')
                    self.assertEqual((await client.head('/integrations/tally/helper/download')).status_code,403)
                    self.assertEqual((await client.get('/integrations/tally/helper/download')).status_code,403)
                    app.dependency_overrides.clear()
                    self.assertEqual((await client.head('/integrations/tally/helper/download')).status_code,401)

    async def test_installer_path_prefers_381_over_360(self):
        import os
        with tempfile.TemporaryDirectory() as folder:
            dl=Path(folder)/'data'/'downloads';dl.mkdir(parents=True)
            (dl/'PhilixaTallyConnectorSetup-3.6.0.exe').write_bytes(b'old')
            (dl/'PhilixaTallyConnectorSetup-3.8.1.exe').write_bytes(b'new')
            prev=os.getcwd()
            try:
                os.chdir(folder)
                chosen=routes.installer_path('base')
                self.assertIsNotNone(chosen)
                self.assertEqual(chosen.name,'PhilixaTallyConnectorSetup-3.8.1.exe')
            finally:
                os.chdir(prev)

    async def test_results_accepts_gzip_and_rejects_gzip_bomb(self):
        import gzip
        import json
        from unittest.mock import AsyncMock
        from app.database.session import get_db

        fake_device=SimpleNamespace(id='dev1',organization_id='org1',revoked=False,credential_hash='hash1')
        fake_db=SimpleNamespace(scalar=AsyncMock(return_value=None),refresh=AsyncMock(return_value=None))
        fake_redis=SimpleNamespace(aclose=AsyncMock(return_value=None))

        app=FastAPI();app.include_router(routes.router)
        app.dependency_overrides[routes.device_auth]=lambda:fake_device
        async def _db(): yield fake_db
        app.dependency_overrides[get_db]=_db

        valid_payload=json.dumps({'id':'a'*32,'data':{'items':['x'*200]*30}}).encode('utf-8')
        gz_valid=gzip.compress(valid_payload)
        gz_bomb=gzip.compress(b'{"id":"' + b'b'*32 + b'","data":{"pad":"' + b'A'*2_100_000 + b'"}}')

        with patch.object(routes,'get_redis_client',AsyncMock(return_value=fake_redis)), \
             patch.object(routes,'consume_result',AsyncMock(return_value=None)) as consume_mock:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
                ok=await client.post('/integrations/tally/helper/results',content=gz_valid,headers={'Content-Type':'application/json','Content-Encoding':'gzip'})
                self.assertEqual(ok.status_code,200)
                self.assertEqual(consume_mock.call_count,1)
                bomb=await client.post('/integrations/tally/helper/results',content=gz_bomb,headers={'Content-Type':'application/json','Content-Encoding':'gzip'})
                self.assertEqual(bomb.status_code,413)
                self.assertEqual(consume_mock.call_count,1)


if __name__=='__main__':unittest.main()
