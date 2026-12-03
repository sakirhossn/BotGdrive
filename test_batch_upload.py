"""Unit tests for /batch (.txt & multi-URL) upload pipeline."""

import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import config
import handlers
import url_service
from state_manager import state_manager


class TestBatchUrlParsing(unittest.TestCase):
    """Test URL extraction and filename hint parsing."""

    def test_extract_urls_from_text_preserves_query_params_and_dedups(self) -> None:
        raw = (
            "# Episode list\n"
            "https://s7.example.com//files/data/Video_E01.mp4?md5=abc123&expires=1796415845\n"
            "https://s7.example.com//files/data/Video_E02.mp4?md5=def456&expires=1796415841,\n"
            "not a url here\n"
            "https://s7.example.com//files/data/Video_E01.mp4?md5=abc123&expires=1796415845\n"
            "ftp://ignored.example.com/file.mp4\n"
        )
        urls = url_service.extract_urls_from_text(raw)
        self.assertEqual(
            urls,
            [
                "https://s7.example.com//files/data/Video_E01.mp4?md5=abc123&expires=1796415845",
                "https://s7.example.com//files/data/Video_E02.mp4?md5=def456&expires=1796415841",
            ],
        )

    def test_extract_filename_hint(self) -> None:
        url = "https://s7.example.com//files/data/Behind_The_Face_2026_S01_E05.mp4?md5=mTgg&expires=1796415845"
        self.assertEqual(url_service.extract_filename_hint(url), "Behind_The_Face_2026_S01_E05.mp4")


class TestBatchUploadHandlers(unittest.IsolatedAsyncioTestCase):
    """Test /batch command, .txt parsing, multi-URL text handling, and sequential execution."""

    def setUp(self) -> None:
        self.user_id = 999001
        self._orig_allowed = set(config.ALLOWED_USER_IDS)
        config.ALLOWED_USER_IDS.add(self.user_id)
        state_manager.clear_user_action(self.user_id)
        url_service._PENDING_TASKS.clear()
        handlers._STOPPED_BATCHES.clear()

    def tearDown(self) -> None:
        config.ALLOWED_USER_IDS.clear()
        config.ALLOWED_USER_IDS.update(self._orig_allowed)
        state_manager.clear_user_action(self.user_id)
        url_service._PENDING_TASKS.clear()
        handlers._STOPPED_BATCHES.clear()

    def _make_message(self, text: str = "", document=None, reply_to_message=None) -> MagicMock:
        msg = MagicMock()
        msg.from_user = MagicMock()
        msg.from_user.id = self.user_id
        msg.from_user.first_name = "Tester"
        msg.from_user.is_bot = False
        msg.chat = MagicMock()
        msg.chat.id = self.user_id
        msg.text = text
        msg.caption = None
        msg.document = document
        msg.reply_to_message = reply_to_message

        wait_msg = MagicMock()
        wait_msg.edit_text = AsyncMock()
        wait_msg.chat = msg.chat
        msg._edits = []

        async def _record_reply(*args, **kwargs):
            wait_msg._last_reply_text = args[0] if args else kwargs.get("text", "")
            wait_msg._last_reply_markup = kwargs.get("reply_markup")
            return wait_msg

        msg.reply_text = AsyncMock(side_effect=_record_reply)
        msg._wait_msg = wait_msg
        return msg

    async def test_batch_command_prompt_then_txt_via_media_handler(self) -> None:
        client = MagicMock()
        cmd_msg = self._make_message(text="/grouplink")
        await handlers.batch_command(client, cmd_msg)

        action = state_manager.get_user_action(self.user_id)
        self.assertIsNotNone(action)
        self.assertEqual(action["action"], "awaiting_batch_links")

        doc = MagicMock()
        doc.file_name = "videos.txt"
        doc.mime_type = "text/plain"
        doc.file_size = 128

        txt_bytes = (
            b"https://example.com/ep1.mp4?md5=111&expires=999\n"
            b"https://example.com/ep2.mp4?md5=222&expires=999\n"
        )
        doc_msg = self._make_message(document=doc)
        doc_msg.download = AsyncMock(return_value=io.BytesIO(txt_bytes))

        with patch("handlers.state_manager.get_upload_folder", return_value=("folder_1", "Series")):
            await handlers.media_handler(client, doc_msg)

        self.assertIsNone(state_manager.get_user_action(self.user_id))
        self.assertEqual(len(url_service._PENDING_TASKS), 1)
        batch_id, task = next(iter(url_service._PENDING_TASKS.items()))
        self.assertEqual(task["type"], "batch")
        self.assertEqual(len(task["urls"]), 2)
        self.assertEqual(task["source_label"], "videos.txt")

        edit_call = doc_msg._wait_msg.edit_text.call_args
        self.assertIn("2", edit_call.args[0])
        cb_data = [
            btn.callback_data
            for row in edit_call.kwargs["reply_markup"].inline_keyboard
            for btn in row
            if getattr(btn, "callback_data", None)
        ]
        self.assertIn(f"act:batch_dl:{batch_id}", cb_data)
        self.assertIn(f"act:batch_cancel:{batch_id}", cb_data)

    async def test_text_handler_detects_multiple_urls_as_batch(self) -> None:
        client = MagicMock()
        msg = self._make_message(
            text="https://example.com/a.mp4\nhttps://example.com/b.mp4\nhttps://example.com/c.mp4"
        )
        with patch("handlers.state_manager.get_upload_folder", return_value=("root", "Root")):
            await handlers.text_handler(client, msg)

        self.assertEqual(len(url_service._PENDING_TASKS), 1)
        _, task = next(iter(url_service._PENDING_TASKS.items()))
        self.assertEqual(task["type"], "batch")
        self.assertEqual(len(task["urls"]), 3)

    async def test_batch_execution_skips_failed_and_uploads_available(self) -> None:
        client = MagicMock()
        client.send_message = AsyncMock()

        batch_id = "deadbeef"
        urls = [
            "https://example.com/good1.mp4",
            "https://example.com/expired.mp4",
            "https://example.com/webpage",
        ]
        url_service.store_pending_task(
            batch_id,
            {
                "type": "batch",
                "urls": urls,
                "source_label": "links.txt",
                "target_id": "drv_folder",
                "target_name": "Movies",
                "user_id": self.user_id,
            },
        )

        cb = MagicMock()
        cb.data = f"act:batch_dl:{batch_id}"
        cb.from_user = MagicMock()
        cb.from_user.id = self.user_id
        cb.answer = AsyncMock()
        cb.message = MagicMock()
        cb.message.chat = MagicMock()
        cb.message.chat.id = self.user_id
        cb.message.edit_text = AsyncMock()

        def fake_probe(url: str):
            if url.endswith("good1.mp4"):
                return {
                    "url": url,
                    "filename": "good1.mp4",
                    "size_bytes": 10,
                    "mime_type": "video/mp4",
                    "host": "example.com",
                    "is_html": False,
                }
            if url.endswith("expired.mp4"):
                raise RuntimeError("HTTP 410 Gone")
            return {
                "url": url,
                "filename": "webpage.html",
                "size_bytes": 100,
                "mime_type": "text/html",
                "host": "example.com",
                "is_html": True,
            }

        def fake_stream(url: str, destination_path, progress_callback=None):
            Path(destination_path).write_bytes(b"0123456789")
            return Path(destination_path), 10, "video/mp4"

        def fake_upload(local_path, filename, mime_type, folder_id, progress_callback=None):
            return {
                "id": "file_123",
                "name": filename,
                "webViewLink": "https://drive.google.com/file/d/file_123/view",
            }

        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                patch.object(config, "DOWNLOADS_DIR", Path(tmpdir)),
                patch("handlers.state_manager.get_upload_folder", return_value=("drv_folder", "Movies")),
                patch("handlers.url_service.probe_url", side_effect=fake_probe),
                patch("handlers.url_service.stream_url_to_file", side_effect=fake_stream),
                patch("handlers.drive_service.default_drive_service.upload_file", side_effect=fake_upload),
            ):
                await handlers.callback_handler(client, cb)
                leftovers = list(Path(tmpdir).glob("*"))
                self.assertEqual(leftovers, [])

        # Should send 1 per-file completion + 1 final batch summary report
        self.assertEqual(client.send_message.await_count, 2)
        summary_text = client.send_message.await_args_list[-1].kwargs["text"]
        self.assertIn("1/3 Uploaded", summary_text)
        self.assertIn("good1.mp4", summary_text)
        self.assertIn("expired.mp4", summary_text)
        self.assertIn("webpage", summary_text)


if __name__ == "__main__":
    unittest.main()
