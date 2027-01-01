"""Which headers, query params, and cookies dependencies have read before the request migrations could change them.

With `run_dependencies_only_once`, most dependencies run before the migrations. If a migration then changes something
that such a dependency has read, the dependency has worked with a value that nobody else gets, so that must be an error.
"""

import copy
import functools
import inspect
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal, NamedTuple, Self, Union, cast

from fastapi import Request
from fastapi.dependencies.models import Dependant
from fastapi.dependencies.utils import _get_param_model, request_params_to_args
from starlette.datastructures import URL, Headers, QueryParams
from starlette.requests import HTTPConnection
from typing_extensions import override

from cadwyn.exceptions import CadwynError
from cadwyn.structure.versions._compat import ModelField, _get_param_aliases

_Kind = Literal["header", "query param", "cookie"]
_Params = Mapping[_Kind, Mapping[str, str]]
# None is for all params of the kind
_Record = Callable[[_Kind, Union[str, None]], None]
# Where the scope of a request has its `ParamReads`
PARAM_READS = "cadwyn_param_reads"


class DeclaredParam(NamedTuple):
    """A param that FastAPI has read for a dependency"""

    kind: _Kind
    field: ModelField
    dependency: str


def get_declared_params(dependants: Sequence[Dependant]) -> list[DeclaredParam]:
    kinds: list[tuple[_Kind, Callable[[Dependant], list[ModelField]]]] = [
        ("header", lambda dependant: dependant.header_params),
        ("query param", lambda dependant: dependant.query_params),
        ("cookie", lambda dependant: dependant.cookie_params),
    ]
    return [
        DeclaredParam(kind, field, get_dependency_name(dependant.call))
        for dependant in dependants
        for kind, get_fields in kinds
        for field in get_fields(dependant)
    ]


def get_dependency_name(call: Any) -> str:
    call = inspect.unwrap(call)
    # Dependencies can be objects with `__call__`, e.g. `HTTPBearer()`
    return getattr(call, "__qualname__", None) or type(call).__qualname__


class ParamReads:
    """The params of one request that dependencies have read themselves, i.e. from the `Request`"""

    def __init__(self, request: Request) -> None:
        super().__init__()
        self._request = request
        self._readers: dict[tuple[_Kind, Union[str, None]], str] = {}
        self._cookies: list[tuple[_RecordedCookies, str]] = []
        self._client_params: Union[_Params, None] = None
        self._changed: Union[set[tuple[_Kind, str]], None] = None
        # Both are there before we start to record, so FastAPI's own reads don't get recorded
        _ = request.headers, request.cookies
        self.raw_headers: list[tuple[bytes, bytes]] = request.scope["headers"]
        # Whoever reads the raw headers reads all of them, e.g. another `Request` with the same scope
        request.scope["headers"] = _RecordedRawHeaders(self.raw_headers, functools.partial(self.record, "a dependency"))
        request.scope[PARAM_READS] = self

    @classmethod
    def of(cls, request: Request) -> "ParamReads":
        return request.scope[PARAM_READS]

    @property
    def are_migrations_done(self) -> bool:
        return self._changed is not None

    def record(self, reader: str, kind: _Kind, name: Union[str, None]) -> None:
        if self._changed is None:
            self._readers.setdefault((kind, name), reader)
        else:
            # Someone has kept e.g. `request.headers` from before the migrations
            self._fail_if_changed(kind, name, reader)

    def give_cookies(self, cookies: dict[str, str], reader: str) -> "_RecordedCookies":
        recorded = _RecordedCookies(cookies, functools.partial(self.record, reader))
        self._cookies.append((recorded, reader))
        return recorded

    def remember_params_of_client(self) -> None:
        # Migrations change the params of the request in place
        self._client_params = {
            "header": Headers(raw=self._request.headers.raw),
            "query param": QueryParams(self._request.query_params.multi_items()),
            "cookie": dict(self._request.cookies),
        }

    def check(self, declared_params: Sequence[DeclaredParam]) -> None:
        """Fail if the migrations have changed what a dependency has read"""
        assert self._client_params is not None  # noqa: S101 # For types
        old = self._client_params
        new: _Params = {
            "header": self._request.headers,
            "query param": self._request.query_params,
            "cookie": self._request.cookies,
        }
        self._changed = set()
        for kind in old:
            old_values, new_values = _get_values(old[kind]), _get_values(new[kind])
            self._changed.update(
                (kind, name)
                for name in old_values.keys() | new_values.keys()
                if old_values.get(name) != new_values.get(name)
            )
        if not self._changed:
            return
        for (kind, name), reader in self._readers.items():
            self._fail_if_changed(kind, name, reader)
        for cookies, reader in self._cookies:
            # C code, e.g. Pydantic's, reads dicts without calling their methods. So we can't know what it has read.
            # If it has read all cookies of an object whose methods someone has called too, we don't notice it
            if not cookies.is_used:
                self._fail_if_changed("cookie", None, reader)
        for param in declared_params:
            names = self._get_changed_names(param, old[param.kind], new[param.kind])
            if names:
                raise _create_error(param.kind, names, param.dependency)

    def forget_changes(self) -> None:
        """Don't fail anymore, because the request has the client's params again"""
        self._changed = None

    def _fail_if_changed(self, kind: _Kind, name: Union[str, None], reader: str) -> None:
        for changed_kind, changed_name in sorted(self._changed or ()):
            if changed_kind == kind and name in (None, changed_name):
                raise _create_error(kind, [changed_name], reader)

    def _get_changed_names(self, param: DeclaredParam, old: Mapping[str, str], new: Mapping[str, str]) -> Sequence[str]:
        """Return what FastAPI would give to the declared param now that it hasn't given to it before the migrations"""
        changed_names = sorted(name for kind, name in self._changed or () if kind == param.kind)
        if _get_param_model(param.field) is not None:
            # The validators of the model can see all params, not only the ones that the model has fields for
            is_changed = request_params_to_args([param.field], old) != request_params_to_args([param.field], new)
            return changed_names if is_changed else ()
        # FastAPI takes the first alias that the request has
        aliases = [alias.lower() if param.kind == "header" else alias for _, alias in _get_param_aliases(param.field)]
        read_aliases = {next((alias for alias in aliases if alias in params), None) for params in (old, new)}
        return [name for name in changed_names if name in read_aliases]


class ClientRequest:
    """What request migrations change in a request, so that we can undo it"""

    def __init__(self, request: Request) -> None:
        super().__init__()
        self._request = request
        self._headers = request.headers
        self._query_params = QueryParams(request.query_params.multi_items())
        self._cookies = dict(request.cookies)
        self._forget_json()

    def restore(self) -> None:
        request = self._request
        request.scope["headers"] = self._headers.raw
        request._headers = self._headers
        # Dependencies can have these objects
        request.query_params._list = self._query_params._list
        request.query_params._dict = self._query_params._dict
        request.cookies.clear()
        request.cookies.update(self._cookies)
        self._forget_json()
        if PARAM_READS in request.scope:
            ParamReads.of(request).forget_changes()

    def _forget_json(self) -> None:
        # Starlette parses it again. Migrations change the object, and FastAPI's validation errors have it too
        vars(self._request).pop("_json", None)


def _get_values(params: Mapping[str, str]) -> dict[str, Any]:
    if isinstance(params, Headers | QueryParams):
        return {name: params.getlist(name) for name in params}
    return dict(params)


def _create_error(kind: _Kind, names: Sequence[str], dependency: str) -> CadwynError:
    name = "`, `".join(names)
    subject = dependency if dependency == _UNKNOWN_DEPENDENCY else f"the dependency `{dependency}`"
    return CadwynError(
        f"A request migration changed the {kind} `{name}`, but {subject} had already read it. With "
        "`run_dependencies_only_once=True`, dependencies run before request migrations, so it got the value that the "
        f"client sent, not the migrated one. Don't change `{name}` in a migration. Instead, make the dependency read "
        "what the clients of every version send."
    )


_UNKNOWN_DEPENDENCY = "a dependency"


def _reduce_to_original(self: Any, _protocol: Any) -> Any:
    """Make `copy` and `pickle` copy the original object. Whoever has the copy has read everything."""
    self._record_everything()
    return copy.copy, (self._recorded,)


class _RecordedHeaders(Headers):
    # The other methods of `Headers` get the headers from `_list`
    def __init__(self, headers: Headers, record: _Record) -> None:
        self._recorded = headers
        self._record = functools.partial(record, "header")
        self._record_everything = functools.partial(self._record, None)

    __reduce_ex__ = _reduce_to_original

    @property
    @override
    def _list(self) -> list[tuple[bytes, bytes]]:  # ty: ignore[incompatible-property-override]
        self._record(None)
        return self._recorded.raw

    @override
    def __getitem__(self, key: str) -> str:
        self._record(key.lower())
        return self._recorded[key]

    @override
    def __contains__(self, key: Any) -> bool:
        self._record(key.lower())
        return key in self._recorded

    @override
    def getlist(self, key: str) -> list[str]:
        self._record(key.lower())
        return self._recorded.getlist(key)


class _RecordedQueryParams(QueryParams):
    # The other methods of `QueryParams` get the params from `_list` and `_dict`
    def __init__(self, query_params: QueryParams, record: _Record) -> None:
        self._recorded = query_params
        self._record = functools.partial(record, "query param")
        self._record_everything = functools.partial(self._record, None)

    __reduce_ex__ = _reduce_to_original

    @property
    @override
    def _list(self) -> list[tuple[str, str]]:
        self._record(None)
        return self._recorded.multi_items()

    @property
    @override
    def _dict(self) -> dict[str, str]:  # ty: ignore[incompatible-property-override]
        self._record(None)
        return dict(self._recorded.items())

    @override
    def __getitem__(self, key: str) -> str:
        self._record(key)
        return self._recorded[key]

    @override
    def __contains__(self, key: Any) -> bool:
        self._record(key)
        return key in self._recorded

    @override
    def getlist(self, key: Any) -> list[str]:
        self._record(key)
        return self._recorded.getlist(key)

    # `QueryParams` are only equal to other objects of their own class
    @override
    def __eq__(self, other: object) -> bool:
        self._record(None)
        return self._recorded == other

    __hash__ = None


def _read_everything(method: str) -> Any:
    def read(self: Any, *args: Any, **kwargs: Any) -> Any:
        self._read(None)
        return getattr(self._recorded, method)(*args, **kwargs)

    return read


class _RecordedCookieName(str):
    """A key of `_RecordedCookies`, which Python compares with the keys that C code looks up in the dict"""

    __slots__ = ("_record",)
    _record: _Record
    __hash__ = str.__hash__

    def __new__(cls, name: str, record: _Record) -> Self:
        self = super().__new__(cls, name)
        self._record = record
        return self

    @override
    def __eq__(self, other: object) -> bool:
        # C code looks up missing keys too, but we only see the ones that are there
        self._record("cookie", None)
        return str.__eq__(self, cast("str", other))


class _RecordedCookies(dict[str, str]):
    """The cookies as a dict that records who reads them. It changes the dict that it has them from."""

    def __init__(self, cookies: dict[str, str], record: _Record) -> None:
        super().__init__({_RecordedCookieName(name, record): value for name, value in cookies.items()})
        self._recorded = cookies
        self._record = record
        self._record_everything = functools.partial(self._read, None)
        self.is_used = False

    __reduce_ex__ = _reduce_to_original

    def _read(self, name: Union[str, None]) -> None:
        self.is_used = True
        self._record("cookie", name)

    @override
    def __getitem__(self, key: str) -> str:
        self._read(key)
        return self._recorded[key]

    @override
    def __contains__(self, key: object) -> bool:
        self._read(key if isinstance(key, str) else None)
        return key in self._recorded

    @override
    def get(self, key: object, default: Any = None, /) -> Any:
        self._read(key if isinstance(key, str) else None)
        return self._recorded.get(cast("str", key), default)


for _method in (
    *("__delitem__", "__eq__", "__ior__", "__iter__", "__len__", "__ne__", "__or__", "__repr__", "__reversed__"),
    *("__ror__", "__setitem__", "clear", "copy", "items", "keys", "pop", "popitem", "setdefault", "update", "values"),
):
    setattr(_RecordedCookies, _method, _read_everything(_method))


class _RecordedRawHeaders(list[tuple[bytes, bytes]]):
    """The headers of the scope as a list that records that someone has read them, and changes the original"""

    def __init__(self, headers: list[tuple[bytes, bytes]], record: _Record) -> None:
        super().__init__(headers)
        self._recorded = headers
        self._record = record
        self._record_everything = functools.partial(self._read, None)

    __reduce_ex__ = _reduce_to_original

    def _read(self, name: None) -> None:
        self._record("header", name)

    def __radd__(self, other: list[Any]) -> list[Any]:
        self._read(None)
        return other + self._recorded


for _method in (
    *("__add__", "__contains__", "__delitem__", "__eq__", "__ge__", "__getitem__", "__gt__", "__iadd__", "__imul__"),
    *("__iter__", "__le__", "__len__", "__lt__", "__mul__", "__ne__", "__repr__", "__reversed__", "__rmul__"),
    *(
        "__setitem__",
        "append",
        "clear",
        "copy",
        "count",
        "extend",
        "index",
        "insert",
        "pop",
        "remove",
        "reverse",
        "sort",
    ),
):
    setattr(_RecordedRawHeaders, _method, _read_everything(_method))


class _RecordedRequest(Request):
    """The request that a dependency gets. It's the request of the endpoint, but we know what is read from this one."""

    # They aren't in `__dict__`, which both requests share
    __slots__ = ("_param_reads", "_reader")
    _param_reads: ParamReads
    _reader: str

    @property
    def _record(self) -> _Record:
        return functools.partial(self._param_reads.record, self._reader)

    @property
    @override
    def headers(self) -> Headers:
        headers = super().headers
        return headers if self._param_reads.are_migrations_done else _RecordedHeaders(headers, self._record)

    @property
    @override
    def query_params(self) -> QueryParams:
        query_params = super().query_params
        if self._param_reads.are_migrations_done:
            return query_params
        return _RecordedQueryParams(query_params, self._record)

    @property
    @override
    def cookies(self) -> dict[str, str]:
        cookies = super().cookies
        if self._param_reads.are_migrations_done:
            return cookies
        return self._param_reads.give_cookies(cookies, self._reader)

    @property
    @override
    def url(self) -> URL:
        self._record_url("url")
        return super().url

    @property
    @override
    def base_url(self) -> URL:
        self._record_url("base_url")
        return super().base_url

    def _record_url(self, name: str) -> None:
        """Record that a URL has the host from the headers. Its query is always the one that the client has sent."""
        if self._param_reads.are_migrations_done:
            return
        self._record("header", "host")
        if not hasattr(self, f"_{name}"):
            # Starlette would go through the recorded headers of the scope to make it, and then it doesn't make it again
            connection = HTTPConnection({**self.scope, "headers": self._param_reads.raw_headers})
            setattr(self, f"_{name}", getattr(connection, name))


@functools.lru_cache(maxsize=32)
def _get_recorded_request_class(request_class: type[Request]) -> type[_RecordedRequest]:
    """Return the class for the requests of a route class that has its own ones"""
    if request_class is Request:
        return _RecordedRequest
    return type(request_class.__name__, (_RecordedRequest, cast("Any", request_class)), {})


def get_recorded_request(request: Request, reader: str) -> Request:
    recorded_class = _get_recorded_request_class(type(request))
    recorded_request = recorded_class.__new__(recorded_class)
    recorded_request.__dict__ = request.__dict__
    recorded_request._param_reads = ParamReads.of(request)
    recorded_request._reader = reader
    return recorded_request
