"""History: treat a client disconnect during a response as a normal close."""

from unittest.mock import MagicMock

import homebench


def test_send_ignores_client_disconnect_during_response_write():
    handler = homebench.Handler.__new__(homebench.Handler)
    handler.send_response = MagicMock()
    handler.send_header = MagicMock()
    handler.end_headers = MagicMock()
    handler.wfile = MagicMock()
    handler.wfile.write.side_effect = ConnectionAbortedError(
        10053, "connection aborted"
    )

    handler.send({"error": "could not infer model name"}, code=400)

    handler.send_response.assert_called_once_with(400)
    handler.end_headers.assert_called_once_with()
    handler.wfile.write.assert_called_once()


def test_send_ignores_broken_pipe_while_flushing_headers():
    handler = homebench.Handler.__new__(homebench.Handler)
    handler.send_response = MagicMock()
    handler.send_header = MagicMock()
    handler.end_headers = MagicMock(side_effect=BrokenPipeError("client closed"))
    handler.wfile = MagicMock()

    handler.send({"error": "could not infer model name"}, code=400)

    handler.end_headers.assert_called_once_with()
    handler.wfile.write.assert_not_called()
