# Copyright (C) 2026 alex-mextner
"""Keep synthetic transport fixtures on the production endpoint binding contract."""

from typing import Any


class Endpoints:
    """Preserve raw RPC while routing controller actors through a bound dispatch."""

    def __init__(self, rpc, controller) -> None:
        self.rpc = rpc
        self.controller = controller
        self.dispatch = rpc

    def bind_media_rpc(self, dispatch) -> None:
        self.dispatch = dispatch

    def media_rpc(self, method, params, deadline) -> Any:
        return self.dispatch(method, params, deadline)
