"""Model status row regressions. No window, network or model downloads required."""
from types import SimpleNamespace
from unittest import TestCase, mock

from openpilot.cereal import custom
from openpilot.selfdrive.ui.sunnypilot import model_info
from openpilot.selfdrive.ui.sunnypilot.layouts.settings import models


class TestModelDownloadStatus(TestCase):
  def setUp(self):
    self.ui = self.enterContext(mock.patch.object(models, "ui_state"))
    self.ui.params.get_bool.return_value = False
    self.ui.params.get.return_value = None
    self.ui.sm.alive = self.ui.sm.valid = {"modelManagerSP": True}
    self.ui.is_offroad.return_value = True
    self.enterContext(mock.patch.object(models, "multilang", language="zh-CHT"))
    self.enterContext(mock.patch.object(models, "device"))
    self.queued = self.enterContext(mock.patch.object(models, "queued_name", return_value=None))
    panel = self.panel = object.__new__(models.ModelsLayout)
    panel.model_manager = custom.ModelManagerSP.new_message(selectedBundle={"internalName": "Test", "status": "failed"}, downloadError="EACCES")
    panel.cancel_download_item = mock.Mock()
    panel.download_item = mock.Mock()
    panel._slot_segments = mock.Mock(return_value=[])
    panel.last_cache_calc_time = float("inf")
    self.update = panel.download_item.action_item.update

  def test_failed_without_progress_and_legacy_manager(self):
    self.assertIn("權限", self.panel._handle_bundle_download_progress())
    self.assertEqual(self.update.call_args.kwargs["status_text"], "下載失敗")
    self.panel.model_manager = SimpleNamespace(selectedBundle=self.panel.model_manager.selectedBundle)
    self.assertEqual(self.panel._handle_bundle_download_progress(), "")
    self.assertEqual(self.update.call_args.kwargs["status_text"], "下載失敗")

  def test_failure_supersedes_cancel_and_clears_on_retry(self):
    bundle = self.panel.model_manager.selectedBundle
    bundle.models = [{"artifact": {"fileName": "test", "downloadProgress": {"status": "downloading", "canceling": True}}}]
    self.assertIn("EACCES", self.panel._handle_bundle_download_progress())
    self.assertFalse(self.update.call_args.kwargs.get("downloading"))
    bundle.status = "downloading"
    bundle.models[0].artifact.downloadProgress.canceling = False
    self.queued.return_value = "Next"
    self.assertEqual(self.panel._handle_bundle_download_progress(), "")
    self.assertTrue(self.update.call_args.kwargs["downloading"])
    self.assertIn("Next", self.update.call_args.kwargs["name"])

  def test_ignore_stale_and_untrusted_errors(self):
    self.ui.sm.alive = {"modelManagerSP": False}
    self.assertEqual(self.panel._handle_bundle_download_progress(), "")
    self.update.assert_called_with(name="", segments=[])
    self.assertIn("HTTP 404", models._download_error_note("HTTP 404"))
    self.assertNotIn("secret", models._download_error_note("HTTP 404: secret"))

  def test_cache_access_error(self):
    with mock.patch.object(model_info.os, "listdir", side_effect=PermissionError):
      self.assertEqual(self.panel._cache_size_text(), models.tr("Unknown"))
      self.assertEqual(f"{model_info.model_cache_size_mb():.1f} MB", "0.0 MB")
