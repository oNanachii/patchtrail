"""Check the same application factory used by Uvicorn with temporary site configuration."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from patchtrail.api import create_app


class CuratedFactoryTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.data = Path(root.name)
        self.env = {
            "PATCHTRAIL_DATA_DIR": str(self.data), "PATCHTRAIL_PUBLIC_DEMO": "true",
            "DEEPSEEK_API_KEY": "operator-fixture-only", "PATCHTRAIL_ADMIN_TOKEN": "admin-fixture",
        }

    def configured_app(self, **flags):
        with patch.dict(os.environ, {**self.env, **flags}, clear=True):
            app = create_app(load_project_env=False)
        self.addCleanup(app.state.service.close)
        return app

    def test_public_demo_requires_its_own_switch_and_credential(self):
        app = self.configured_app(PATCHTRAIL_CURATED_API_KEY="site-fixture")
        self.assertEqual(app.state.service.curated_availability()["reason"], "curated_demo_disabled")

        app = self.configured_app(PATCHTRAIL_CURATED_DEMO="true")
        self.assertEqual(app.state.service.curated_availability()["reason"], "model_unavailable")

        app = self.configured_app(PATCHTRAIL_CURATED_DEMO="true", PATCHTRAIL_CURATED_API_KEY="site-fixture")
        service = app.state.service
        self.assertEqual(service.demo_limiter.max_starts, 2)
        self.assertEqual(service.billing.cap, 2)
        self.assertEqual(service.billing.api_key, "site-fixture")
        self.assertEqual(service.settings.api_key, "operator-fixture-only")
        self.assertEqual(service.curated_availability(), {"available": True, "reason": None})
        with TestClient(app) as client, patch.object(service.runner, "available", return_value=True):
            response = client.get("/api/health")
            self.assertTrue(response.json()["curated_demo"]["available"])
            self.assertNotIn("site-fixture", response.text)
            self.assertNotIn("operator-fixture-only", response.text)

    def test_malformed_limits_disable_only_the_sponsored_model(self):
        for values, expected in [
            ({"PATCHTRAIL_CURATED_IP_LIMIT": "0"}, "daily_limiter_unavailable"),
            ({"PATCHTRAIL_CURATED_IP_LIMIT": "two"}, "daily_limiter_unavailable"),
            ({"PATCHTRAIL_CURATED_DAILY_CNY": "NaN"}, "billing_unavailable"),
            ({"PATCHTRAIL_CURATED_DAILY_CNY": "off"}, "billing_unavailable"),
        ]:
            with self.subTest(values=values):
                with self.assertLogs("patchtrail.api", level="WARNING"):
                    service = self.configured_app(PATCHTRAIL_CURATED_DEMO="true",
                                                  PATCHTRAIL_CURATED_API_KEY="site-fixture", **values).state.service
                self.assertTrue(service.settings.public_demo)
                self.assertEqual(service.curated_availability(), {"available": False, "reason": expected})

    def test_custom_caps_and_global_switch(self):
        service = self.configured_app(PATCHTRAIL_CURATED_DEMO="true", PATCHTRAIL_CURATED_IP_LIMIT="4",
                                      PATCHTRAIL_CURATED_DAILY_CNY="1.5",
                                      PATCHTRAIL_CURATED_API_KEY="site-fixture").state.service
        self.assertEqual(service.demo_limiter.max_starts, 4)
        self.assertEqual(service.billing.cap, 1.5)
        service = self.configured_app(PATCHTRAIL_PUBLIC_DEMO="false", PATCHTRAIL_CURATED_DEMO="true",
                                      PATCHTRAIL_CURATED_API_KEY="site-fixture").state.service
        self.assertIsNone(service.billing)
        self.assertEqual(service.curated_availability()["reason"], "public_demo_disabled")
