"""Run AKShare's single-transport readers with a request-local HTTP client."""
from __future__ import annotations

from types import FunctionType
from typing import Callable

from src.common.http_client import http_session


def read_ak(fn: Callable, *, bypass_proxy: bool, observe: Callable | None = None, **params):
    """Bind leaf GETs without changing AKShare modules or process proxy settings.

    AKShare readers import either utils.http or requests and have no session
    argument. Keep the original parser, defaults and closures. Only the local
    function's transport binding differs. Refuse an unknown SDK transport.
    """
    if not isinstance(fn, FunctionType) or not fn.__module__.startswith("akshare."):
        return fn(**params)  # injected reader
    bindings = {"http", "requests"}.intersection(fn.__code__.co_names, fn.__globals__)
    if not bindings:
        raise RuntimeError("行情接口请求方式已变化，无法核实本次连接")

    with http_session(bypass_proxy) as session:
        class Client:
            @staticmethod
            def get(url, **kwargs):
                kwargs.setdefault("timeout", (5, 15))
                response = session.get(url, **kwargs)
                response.raise_for_status()
                if observe is not None:
                    observe(response.json())
                return response

        namespace = dict(fn.__globals__, **dict.fromkeys(bindings, Client))
        reader = FunctionType(fn.__code__, namespace, fn.__name__, fn.__defaults__, fn.__closure__)
        reader.__kwdefaults__ = fn.__kwdefaults__
        return reader(**params)
