"""Complete technical error logging regressions."""
import asyncio
import logging
import unittest
from types import SimpleNamespace
from unittest import mock

from custom_components.dahua_talk.error_logging import log_exception, log_stderr, redact_secrets


class ErrorLoggingTests(unittest.IsolatedAsyncioTestCase):
    async def test_error_log_preserves_long_original_and_full_cause_chain(self):
        logger=mock.Mock(spec=logging.Logger)
        original='ORIGINAL-BEGIN '+('detalle '*1600)+' ORIGINAL-END'
        try:
            try:raise ValueError(original)
            except ValueError as exc:raise RuntimeError('operation failed') from exc
        except RuntimeError as exc:
            log_exception(logger,'Playback',exc)
            log_exception(logger,'Duplicate caller',exc)
        logger.error.assert_called_once()
        logged=logger.error.call_args.args[2]
        self.assertIn(original,logged)
        self.assertIn('Traceback (most recent call last)',logged)
        self.assertIn('direct cause',logged)
        self.assertIn('RuntimeError: operation failed',logged)

    async def test_ffmpeg_stderr_is_not_discarded_or_truncated(self):
        logger=mock.Mock(spec=logging.Logger)
        first='FFMPEG ORIGINAL '+('á😀error '*1500)
        second='LAST ERROR without newline'
        stream=asyncio.StreamReader()
        stream.feed_data((first+'\n'+second).encode());stream.feed_eof()
        await log_stderr(stream,logger,'Decoder')
        self.assertEqual([call.args[2] for call in logger.error.call_args_list],[first,second])

    async def test_only_credentials_are_redacted(self):
        error='ERROR http://user:password@fixture/path?authSig=secret&detail=keep ORIGINAL-END'
        self.assertEqual(redact_secrets(error),
            'ERROR http://[REDACTED]@fixture/path?authSig=[REDACTED]&detail=keep ORIGINAL-END')
