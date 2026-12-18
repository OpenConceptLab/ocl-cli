"""Synchronous client for the Open Concept Lab API (httpx, with retries).

The open core shared by the `ocl` command and other OCL tools.
"""

import platform
import sys
from typing import Any, Optional
from urllib.parse import quote, unquote

import httpx
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from openconceptlab import __version__

# A POST is not idempotent: retry it only when the request never reached the server.
_RETRY_IF_NOT_SENT = retry_if_exception_type((httpx.ConnectError, httpx.ConnectTimeout))


class APIError(Exception):
    """Structured API error with status code and detail.

    ``body`` is the error response's parsed JSON, or its text when it isn't JSON;
    it is None when the error didn't come from an HTTP response.
    """

    def __init__(self, message: str, status_code: int = 0, detail: str = "", body: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail
        self.body = body

    def to_dict(self) -> dict:
        d = {"error": str(self), "status_code": self.status_code}
        if self.detail:
            d["detail"] = self.detail
        return d


def _repo_type_stem(repo_type: str) -> str:
    """Convert 'source'/'collection' to plural URL segment."""
    if repo_type == "source":
        return "sources"
    elif repo_type == "collection":
        return "collections"
    else:
        raise ValueError(f"repo_type must be 'source' or 'collection', got '{repo_type}'")


def _segment(value: Any) -> str:
    """Encode a caller's value (an ID, a version, a key) as one path segment.

    Refuses a value that would name a different endpoint: empty, ``.``, ``..`` or
    containing ``/``, which the server decodes back into a separator.
    """
    text = str(value)
    if text in ("", ".", "..") or "/" in text:
        raise APIError(f"Invalid identifier {text!r}: it can't be used in an API path", status_code=0)
    return quote(text, safe="")


def _resolve_dot_segments(path: str) -> str:
    """The path with its ``.`` and ``..`` segments resolved, as a normalizing server routes it."""
    parts: list[str] = []
    for part in path.split("/"):
        if part == "..":
            if parts:
                parts.pop()
        elif part not in ("", "."):
            parts.append(part)
    return "/" + "/".join(parts)


def _path_readings(path: str) -> Optional[list[str]]:
    """Ways a server or gateway may route a decoded path.

    At each of five decoding depths: as is; with dot segments resolved; with
    backslashes read as slashes; and with ``;`` parameters dropped from each segment
    too. Every path gives the same number of readings, so two paths can be compared
    reading by reading. None when the path is still changing after the last depth.
    """
    readings: list[str] = []
    for _ in range(5):
        slashed = path.replace("\\", "/")
        unparameterized = "/".join(part.split(";")[0] for part in slashed.split("/"))
        readings += [
            path,
            _resolve_dot_segments(path),
            _resolve_dot_segments(slashed),
            _resolve_dot_segments(unparameterized),
        ]
        path, previous = unquote(path), path
    return readings if path == previous else None


def _within(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def _validate_owner_type(owner_type: str) -> None:
    if owner_type not in ("users", "orgs"):
        raise ValueError(f"owner_type must be 'users' or 'orgs', got '{owner_type}'")


def _build_repo_endpoint(
    owner_type: str,
    owner: str,
    repo_type: str,
    repo: str,
    repo_version: Optional[str] = None,
    suffix: str = "",
) -> str:
    """Build a repository-scoped endpoint URL."""
    _validate_owner_type(owner_type)
    stem = _repo_type_stem(repo_type)
    base = f"/{owner_type}/{_segment(owner)}/{stem}/{_segment(repo)}"
    if repo_version:
        base = f"{base}/{_segment(repo_version)}"
    return f"{base}/{suffix}" if suffix else f"{base}/"


class _HTTPClient(httpx.Client):
    def request(self, *args: Any, **kwargs: Any) -> httpx.Response:
        # httpx decodes a URL's host when it builds a request, a redirect's next one included.
        try:
            return super().request(*args, **kwargs)
        except UnicodeError as e:  # idna's error for a host that isn't a valid domain name
            raise APIError(f"Refusing a URL whose host isn't a valid domain name: {e}", status_code=0) from e


class OCLAPIClient:
    """Synchronous client for the OCL API."""

    DEFAULT_BASE_URL = "https://api.openconceptlab.org"

    def __init__(
        self,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        *,
        auth_scheme: str = "Token",
        client_name: Optional[str] = None,
        headers: Optional[dict[str, str]] = None,
        timeout: float = 30.0,
    ):
        """Create a client.

        ``auth_scheme`` is ``"Token"`` for an OCL API token or ``"Bearer"`` for an
        OIDC access token. ``client_name`` identifies the calling tool in
        ``X-OCL-CLIENT`` and the User-Agent. ``headers`` are sent on every request
        and override the defaults.
        """
        self.base_url = (base_url or self.DEFAULT_BASE_URL).rstrip("/")
        self._base = httpx.URL(self.base_url)
        self.token = token
        self.debug = False
        self.show_request = False
        self._show_request_server_printed = False

        name = client_name or f"openconceptlab/{__version__}"
        default_headers = {
            "Accept": "application/json",
            "X-OCL-CLIENT": name,
            "User-Agent": f"{name} (httpx/{httpx.__version__}; python/{platform.python_version()})",
        }
        if self.token:
            default_headers["Authorization"] = f"{auth_scheme} {self.token}"
        merged = httpx.Headers(default_headers)
        merged.update(headers or {})

        self.client = _HTTPClient(
            base_url=self.base_url,
            headers=merged,
            timeout=timeout,
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
            event_hooks={"request": [self._check_destination]},
        )

    def _check_destination(self, request: httpx.Request) -> None:
        """Refuse any request outside the API's origin and path: the token goes only there.

        Hosts are compared in their encoded (punycode) form. A path prefix must hold
        for the raw path, and for each reading of the decoded path against the same
        reading of the prefix (``_path_readings``).
        """
        base, url = self._base, request.url
        if url.userinfo:
            raise APIError("Refusing to send a request with credentials in its URL", status_code=0)
        if (url.scheme, url.raw_host, url.port) != (base.scheme, base.raw_host, base.port) or not self._within_prefix(url):
            raise APIError(
                f"Refusing to send a request outside {base.scheme}://{base.raw_host.decode()}{base.path.rstrip('/')}: "
                f"{url.raw_host.decode('ascii', 'replace')}",
                status_code=0,
            )

    def _within_prefix(self, url: httpx.URL) -> bool:
        prefix = self._base.path.rstrip("/")
        if not prefix:
            return True
        raw_prefix = self._base.raw_path.decode("ascii").rstrip("/")
        if not _within(url.raw_path.decode("ascii").split("?")[0], raw_prefix):
            return False
        readings, prefix_readings = _path_readings(url.path), _path_readings(prefix)
        return bool(readings and prefix_readings) and all(
            _within(path, p) for path, p in zip(readings, prefix_readings)
        )

    def close(self):
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def _log_request(self, method: str, endpoint: str, params: dict | None = None,
                     body: Any = None):
        if self.debug:
            url = f"{self.base_url}{endpoint}"
            if params:
                from urllib.parse import urlencode
                url = f"{url}?{urlencode(params, doseq=True)}"
            print(f"  {method} {url}", file=sys.stderr)
            if body is not None:
                import json as _json
                print(f"  Body: {_json.dumps(body, default=str)}", file=sys.stderr)
        if self.show_request:
            if not self._show_request_server_printed:
                print(f"Server: {self.base_url}", file=sys.stderr)
                self._show_request_server_printed = True
            url = endpoint
            if params:
                from urllib.parse import urlencode
                url = f"{url}?{urlencode(params, doseq=True)}"
            print(f"  → {method} {url}", file=sys.stderr)

    def _handle_error(self, response: httpx.Response) -> None:
        """Convert HTTP errors to APIError."""
        if response.status_code < 400:
            return
        try:
            body = response.json()
        except Exception:
            body = response.text
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After", "60")
            raise APIError(
                f"Rate limit exceeded. Retry after {retry_after}s",
                status_code=429,
                body=body,
            )
        raise APIError(
            f"HTTP {response.status_code}",
            status_code=response.status_code,
            detail=str(body),
            body=body,
        )

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=4, max=60),
        retry=retry_if_exception_type((httpx.TimeoutException, httpx.NetworkError)),
        reraise=True,
    )
    def get(self, endpoint: str, params: Optional[dict] = None, timeout: Optional[float] = None) -> Any:
        self._log_request("GET", endpoint, params)
        kwargs: dict[str, Any] = {"params": params}
        if timeout is not None:
            kwargs["timeout"] = timeout
        response = self.client.get(endpoint, **kwargs)
        self._handle_error(response)
        return response.json()

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=4, max=60),
        retry=_RETRY_IF_NOT_SENT,
        reraise=True,
    )
    def post(self, endpoint: str, json: Optional[dict] = None, params: Optional[dict] = None) -> Any:
        self._log_request("POST", endpoint, params, body=json)
        response = self.client.post(endpoint, json=json, params=params)
        self._handle_error(response)
        return response.json()

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=4, max=60),
        retry=retry_if_exception_type((httpx.TimeoutException, httpx.NetworkError)),
        reraise=True,
    )
    def put(self, endpoint: str, json: Optional[dict] = None, params: Optional[dict] = None) -> Any:
        self._log_request("PUT", endpoint, params, body=json)
        response = self.client.put(endpoint, json=json, params=params)
        self._handle_error(response)
        return response.json()

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=4, max=60),
        retry=retry_if_exception_type((httpx.TimeoutException, httpx.NetworkError)),
        reraise=True,
    )
    def patch(self, endpoint: str, json: Optional[dict] = None, params: Optional[dict] = None) -> Any:
        self._log_request("PATCH", endpoint, params, body=json)
        response = self.client.patch(endpoint, json=json, params=params)
        self._handle_error(response)
        return response.json()

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=4, max=60),
        retry=retry_if_exception_type((httpx.TimeoutException, httpx.NetworkError)),
        reraise=True,
    )
    def delete(self, endpoint: str, params: Optional[dict] = None) -> Any:
        self._log_request("DELETE", endpoint, params)
        response = self.client.delete(endpoint, params=params)
        self._handle_error(response)
        if response.status_code == 204:
            return {}
        return response.json()

    def request(
        self,
        method: str,
        endpoint: str,
        params: Optional[dict] = None,
        json: Optional[dict] = None,
        follow_redirects: bool = False,
        timeout: Optional[float] = None,
    ) -> httpx.Response:
        """Low-level request returning the raw httpx.Response.

        Unlike get/post/delete, this does NOT call _handle_error().
        Callers are responsible for interpreting status codes.
        Used for APIs with non-standard status code semantics (e.g. exports).
        """
        self._log_request(method, endpoint, params, body=json)
        kwargs: dict[str, Any] = {"params": params, "follow_redirects": follow_redirects}
        if json is not None:
            kwargs["json"] = json
        if timeout is not None:
            kwargs["timeout"] = timeout
        return self.client.request(method, endpoint, **kwargs)

    # ── Helpers ──────────────────────────────────────────────────────

    def _normalize(self, response: Any, headers: Optional[dict] = None) -> dict:
        """Normalize list responses to {count, results} format.

        When ``headers`` are provided (from _get_list), ``num_found`` is used
        as the authoritative total count for pagination.
        """
        num_found = int(headers.get("num_found", 0)) if headers else 0
        if isinstance(response, list):
            return {"count": num_found or len(response), "results": response}
        if isinstance(response, dict) and num_found:
            response["count"] = num_found
        return response

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=4, max=60),
        retry=retry_if_exception_type((httpx.TimeoutException, httpx.NetworkError)),
        reraise=True,
    )
    def _get_list(self, endpoint: str, params: Optional[dict] = None) -> dict:
        """GET a list endpoint, preserving pagination headers.

        The OCL API returns lists with pagination metadata in response
        headers (num_found, num_returned, page_number).  The standard
        get() discards headers, so this method captures them and feeds
        them to _normalize() for correct total counts.
        """
        self._log_request("GET", endpoint, params)
        response = self.client.get(endpoint, params=params)
        self._handle_error(response)
        return self._normalize(response.json(), headers=dict(response.headers))

    def _require_auth(self) -> None:
        if not self.token:
            raise APIError("Authentication required. Run 'ocl login' first.", status_code=401)

    # ── High-level API methods ───────────────────────────────────────

    def get_user(self) -> dict:
        """Get current authenticated user info."""
        self._require_auth()
        return self.get("/user/")

    # ── Organization operations ────────────────────────────────────

    def list_orgs(
        self,
        query: Optional[str] = None,
        verbose: bool = False,
        limit: int = 25,
        page: int = 1,
    ) -> dict:
        """List/search organizations."""
        params: dict[str, Any] = {"limit": limit, "page": page}
        if query:
            params["q"] = query
        if verbose:
            params["verbose"] = True
        return self._get_list("/orgs/", params=params)

    def get_org(self, org: str) -> dict:
        """Get a specific organization."""
        return self.get(f"/orgs/{_segment(org)}/")

    def list_org_repos(
        self,
        org: str,
        repo_type: str = "all",
        limit: int = 20,
        page: int = 1,
    ) -> dict:
        """List repositories owned by an organization."""
        params: dict[str, Any] = {"limit": limit, "page": page}
        if repo_type != "all":
            params["repoType"] = "Source" if repo_type == "source" else "Collection"
        return self._get_list(f"/orgs/{_segment(org)}/repos/", params=params)

    # ── User operations ──────────────────────────────────────────

    def list_users(
        self,
        query: Optional[str] = None,
        verbose: bool = False,
        limit: int = 25,
        page: int = 1,
    ) -> dict:
        """List/search users."""
        params: dict[str, Any] = {"limit": limit, "page": page}
        if query:
            params["q"] = query
        if verbose:
            params["verbose"] = True
        return self._get_list("/users/", params=params)

    def get_user_detail(self, username: str) -> dict:
        """Get a specific user by username."""
        return self.get(f"/users/{_segment(username)}/")

    def list_user_repos(
        self,
        username: str,
        repo_type: str = "all",
        limit: int = 20,
        page: int = 1,
    ) -> dict:
        """List repositories owned by a user."""
        params: dict[str, Any] = {"limit": limit, "page": page}
        if repo_type != "all":
            params["repoType"] = "Source" if repo_type == "source" else "Collection"
        return self._get_list(f"/users/{_segment(username)}/repos/", params=params)

    def list_user_orgs(self, username: str, limit: int = 100) -> dict:
        """List organizations a user belongs to."""
        return self._get_list(f"/users/{_segment(username)}/orgs/", params={"limit": limit, "verbose": "true"})

    def get_org_members(self, org: str, limit: int = 100) -> dict:
        """List members of an organization."""
        return self._get_list(f"/orgs/{_segment(org)}/members/", params={"limit": limit})

    def search_repos(
        self,
        query: Optional[str] = None,
        owner: Optional[str] = None,
        owner_type: str = "all",
        repo_type: str = "all",
        custom_validation_schema: Optional[str] = None,
        updated_since: Optional[str] = None,
        all_versions: bool = False,
        verbose: bool = False,
        limit: int = 20,
        page: int = 1,
    ) -> dict:
        """Search for repositories (sources and collections)."""
        params: dict[str, Any] = {"limit": limit, "page": page}
        if verbose:
            params["verbose"] = True
        if query:
            params["q"] = query
        if repo_type != "all":
            params["repoType"] = "Source" if repo_type == "source" else "Collection"
        if custom_validation_schema:
            params["customValidationSchema"] = custom_validation_schema
        if updated_since:
            params["updatedSince"] = updated_since
        if all_versions:
            params["allVersions"] = "true"

        # Use scoped endpoint when owner is specified
        if owner and owner_type and owner_type != "all":
            _validate_owner_type(owner_type)
            endpoint = f"/{owner_type}/{_segment(owner)}/repos/"
        elif owner:
            # Default to orgs scope
            endpoint = f"/orgs/{_segment(owner)}/repos/"
        else:
            # Global search — add owner/ownerType as query params
            endpoint = "/repos/"
            if owner_type != "all":
                params["ownerType"] = "Organization" if owner_type == "orgs" else "User"

        return self._get_list(endpoint, params=params)

    def get_repo(
        self,
        owner: str,
        repo: str,
        owner_type: str = "orgs",
        repo_type: str = "source",
        repo_version: Optional[str] = None,
        include_summary: bool = False,
    ) -> dict:
        """Get a specific repository, optionally at a version."""
        endpoint = _build_repo_endpoint(owner_type, owner, repo_type, repo, repo_version)
        params = {}
        if include_summary:
            params["includeSummary"] = "true"
        return self.get(endpoint, params=params or None)

    def get_repo_versions(
        self,
        owner: str,
        repo: str,
        owner_type: str = "orgs",
        repo_type: str = "source",
        released: Optional[bool] = None,
        processing: Optional[bool] = None,
        updated_since: Optional[str] = None,
        limit: int = 20,
        page: int = 1,
    ) -> dict:
        """List versions for a repository."""
        endpoint = _build_repo_endpoint(owner_type, owner, repo_type, repo, suffix="versions/")
        params: dict[str, Any] = {"limit": limit, "page": page}
        if released is not None:
            params["released"] = str(released).lower()
        if processing is not None:
            params["processing"] = str(processing).lower()
        if updated_since:
            params["updatedSince"] = updated_since
        return self._get_list(endpoint, params=params)

    def search_concepts(
        self,
        query: Optional[str] = None,
        owner: Optional[str] = None,
        owner_type: Optional[str] = None,
        repo_type: Optional[str] = None,
        repo: Optional[str] = None,
        repo_version: Optional[str] = None,
        concept_class: Optional[str] = None,
        datatype: Optional[str] = None,
        locale: Optional[str] = None,
        include_retired: bool = False,
        include_mappings: bool = False,
        include_inverse_mappings: bool = False,
        updated_since: Optional[str] = None,
        sort: Optional[str] = None,
        verbose: bool = False,
        limit: int = 20,
        page: int = 1,
    ) -> dict:
        """Search for concepts globally or within a repository."""
        params: dict[str, Any] = {"limit": limit, "page": page}
        if verbose:
            params["verbose"] = True
        if query:
            params["q"] = query
        if concept_class:
            params["conceptClass"] = concept_class
        if datatype:
            params["datatype"] = datatype
        if locale:
            params["locale"] = locale
        if include_retired:
            params["includeRetired"] = "true"
        if include_mappings:
            params["includeMappings"] = "true"
        if include_inverse_mappings:
            params["includeInverseMappings"] = "true"
        if updated_since:
            params["updatedSince"] = updated_since
        if sort:
            params["sortAsc"] = sort if not sort.startswith("-") else None
            if sort.startswith("-"):
                params["sortDesc"] = sort[1:]
        # Determine endpoint scope — use narrowest available
        if all([owner_type, owner, repo_type, repo]):
            endpoint = _build_repo_endpoint(
                owner_type, owner, repo_type, repo, repo_version, suffix="concepts/"
            )
        elif owner and repo:
            ot = owner_type or "orgs"
            rt = repo_type or "source"
            endpoint = _build_repo_endpoint(ot, owner, rt, repo, repo_version, suffix="concepts/")
        else:
            # Global search — add owner/ownerType as query params
            endpoint = "/concepts/"
            if owner:
                params["owner"] = owner
            if owner_type and owner_type not in ("all",):
                params["ownerType"] = "Organization" if owner_type == "orgs" else "User"

        return self._get_list(endpoint, params=params)

    def get_concept(
        self,
        owner: str,
        source: str,
        concept_id: str,
        owner_type: str = "orgs",
        repo_version: Optional[str] = None,
        concept_version: Optional[str] = None,
        include_mappings: bool = False,
        include_inverse_mappings: bool = False,
        verbose: bool = False,
    ) -> dict:
        """Get a single concept."""
        _validate_owner_type(owner_type)
        stem = _repo_type_stem("source")
        base = f"/{owner_type}/{_segment(owner)}/{stem}/{_segment(source)}"
        if repo_version:
            base = f"{base}/{_segment(repo_version)}"
        endpoint = f"{base}/concepts/{_segment(concept_id)}/"
        if concept_version:
            endpoint = f"{base}/concepts/{_segment(concept_id)}/{_segment(concept_version)}/"

        params: dict[str, Any] = {}
        if include_mappings:
            params["includeMappings"] = "true"
        if include_inverse_mappings:
            params["includeInverseMappings"] = "true"
        if verbose:
            params["verbose"] = "true"

        return self.get(endpoint, params=params or None)

    def get_concept_versions(
        self,
        owner: str,
        source: str,
        concept_id: str,
        owner_type: str = "orgs",
        limit: int = 20,
        page: int = 1,
    ) -> dict:
        """List version history for a concept."""
        _validate_owner_type(owner_type)
        endpoint = f"/{owner_type}/{_segment(owner)}/sources/{_segment(source)}/concepts/{_segment(concept_id)}/versions/"
        return self._get_list(endpoint, params={"limit": limit, "page": page})

    def get_concept_names(
        self,
        owner: str,
        source: str,
        concept_id: str,
        owner_type: str = "orgs",
    ) -> dict:
        """List names for a concept."""
        _validate_owner_type(owner_type)
        endpoint = f"/{owner_type}/{_segment(owner)}/sources/{_segment(source)}/concepts/{_segment(concept_id)}/names/"
        return self._get_list(endpoint)

    def get_concept_descriptions(
        self,
        owner: str,
        source: str,
        concept_id: str,
        owner_type: str = "orgs",
    ) -> dict:
        """List descriptions for a concept."""
        _validate_owner_type(owner_type)
        endpoint = f"/{owner_type}/{_segment(owner)}/sources/{_segment(source)}/concepts/{_segment(concept_id)}/descriptions/"
        return self._get_list(endpoint)

    def get_concept_extras(
        self,
        owner: str,
        source: str,
        concept_id: str,
        owner_type: str = "orgs",
    ) -> dict:
        """Get extras (custom attributes) for a concept."""
        _validate_owner_type(owner_type)
        endpoint = f"/{owner_type}/{_segment(owner)}/sources/{_segment(source)}/concepts/{_segment(concept_id)}/extras/"
        return self.get(endpoint)

    def search_mappings(
        self,
        query: Optional[str] = None,
        owner: Optional[str] = None,
        owner_type: Optional[str] = None,
        repo_type: Optional[str] = None,
        repo: Optional[str] = None,
        repo_version: Optional[str] = None,
        map_type: Optional[str] = None,
        from_source: Optional[str] = None,
        from_concept: Optional[str] = None,
        from_concept_owner: Optional[str] = None,
        to_source: Optional[str] = None,
        to_concept: Optional[str] = None,
        to_concept_owner: Optional[str] = None,
        include_retired: bool = False,
        updated_since: Optional[str] = None,
        sort: Optional[str] = None,
        verbose: bool = False,
        limit: int = 20,
        page: int = 1,
    ) -> dict:
        """Search for mappings globally or within a repository."""
        params: dict[str, Any] = {"limit": limit, "page": page}
        if verbose:
            params["verbose"] = True
        if query:
            params["q"] = query
        if map_type:
            params["mapType"] = map_type
        if from_source:
            params["fromConceptSource"] = from_source
        if from_concept:
            params["fromConcept"] = from_concept
        if from_concept_owner:
            params["fromConceptOwner"] = from_concept_owner
        if to_source:
            params["toConceptSource"] = to_source
        if to_concept:
            params["toConcept"] = to_concept
        if to_concept_owner:
            params["toConceptOwner"] = to_concept_owner
        if include_retired:
            params["includeRetired"] = "true"
        if updated_since:
            params["updatedSince"] = updated_since
        if sort:
            params["sortAsc"] = sort if not sort.startswith("-") else None
            if sort.startswith("-"):
                params["sortDesc"] = sort[1:]
        # Determine endpoint scope — use narrowest available
        if all([owner_type, owner, repo_type, repo]):
            endpoint = _build_repo_endpoint(
                owner_type, owner, repo_type, repo, repo_version, suffix="mappings/"
            )
        elif owner and repo:
            ot = owner_type or "orgs"
            rt = repo_type or "source"
            endpoint = _build_repo_endpoint(ot, owner, rt, repo, repo_version, suffix="mappings/")
        else:
            # Global search — add owner/ownerType as query params
            endpoint = "/mappings/"
            if owner:
                params["owner"] = owner
            if owner_type and owner_type not in ("all",):
                params["ownerType"] = "Organization" if owner_type == "orgs" else "User"

        return self._get_list(endpoint, params=params)

    def get_mapping(
        self,
        owner: str,
        source: str,
        mapping_id: str,
        owner_type: str = "orgs",
        repo_version: Optional[str] = None,
    ) -> dict:
        """Get a single mapping."""
        _validate_owner_type(owner_type)
        base = f"/{owner_type}/{_segment(owner)}/sources/{_segment(source)}"
        if repo_version:
            base = f"{base}/{_segment(repo_version)}"
        return self.get(f"{base}/mappings/{_segment(mapping_id)}/")

    def get_mapping_versions(
        self,
        owner: str,
        source: str,
        mapping_id: str,
        owner_type: str = "orgs",
        limit: int = 20,
        page: int = 1,
    ) -> dict:
        """List version history for a mapping."""
        _validate_owner_type(owner_type)
        endpoint = f"/{owner_type}/{_segment(owner)}/sources/{_segment(source)}/mappings/{_segment(mapping_id)}/versions/"
        return self._get_list(endpoint, params={"limit": limit, "page": page})

    def cascade(
        self,
        owner: str,
        repo: str,
        concept_id: str,
        owner_type: str = "orgs",
        repo_type: str = "source",
        repo_version: Optional[str] = None,
        map_types: Optional[list[str]] = None,
        exclude_map_types: Optional[list[str]] = None,
        return_map_types: Optional[list[str]] = None,
        method: str = "sourcetoconcepts",
        cascade_hierarchy: bool = True,
        cascade_mappings: bool = True,
        cascade_levels: str = "*",
        reverse: bool = False,
        view: str = "hierarchy",
        verbose: bool = False,
        omit_if_exists_in: Optional[str] = None,
        equivalency_map_type: Optional[str] = None,
    ) -> dict:
        """Execute $cascade operation on a concept."""
        endpoint = _build_repo_endpoint(
            owner_type, owner, repo_type, repo, repo_version,
            suffix=f"concepts/{_segment(concept_id)}/$cascade/"
        )

        params: dict[str, Any] = {}
        if verbose:
            params["verbose"] = True
        if map_types:
            params["mapTypes"] = ",".join(map_types)
        if exclude_map_types:
            params["excludeMapTypes"] = ",".join(exclude_map_types)
        if return_map_types:
            params["returnMapTypes"] = ",".join(return_map_types)
        if method != "sourcetoconcepts":
            params["method"] = method
        if not cascade_hierarchy:
            params["cascadeHierarchy"] = "false"
        if not cascade_mappings:
            params["cascadeMappings"] = "false"
        if cascade_levels != "*":
            params["cascadeLevels"] = cascade_levels
        if reverse:
            params["reverse"] = "true"
        if view != "hierarchy":
            params["view"] = view
        else:
            params["view"] = "hierarchy"
        if omit_if_exists_in:
            params["omitIfExistsIn"] = omit_if_exists_in
        if equivalency_map_type:
            params["equivalencyMapType"] = equivalency_map_type

        result = self.get(endpoint, params=params or None, timeout=120.0)
        if isinstance(result, list):
            return {"resourceType": "Bundle", "type": "searchset", "entry": result}
        return result

    def match_concepts(
        self,
        terms: list[str],
        target_repo_url: str,
        concept_class: Optional[str] = None,
        datatype: Optional[str] = None,
        limit: int = 5,
        include_retired: bool = False,
        include_mappings: bool = False,
        semantic: bool = True,
        verbose: bool = False,
        reranker: bool = False,
        rows: Optional[list[dict]] = None,
    ) -> dict:
        """Match concepts using the $match endpoint.

        ``rows`` sends full rows (a ``name`` plus properties such as
        ``concept_class``, ``datatype``, ``description`` or ``synonyms``) instead
        of building ``{"name": term}`` rows from ``terms``. ``reranker`` asks OCL
        to rerank the candidates.
        """
        rows = rows if rows is not None else [{"name": term} for term in terms]
        body: dict[str, Any] = {
            "rows": rows,
            "target_repo_url": target_repo_url,
        }
        filters: dict[str, Any] = {}
        if concept_class:
            filters["concept_class"] = concept_class
        if datatype:
            filters["datatype"] = datatype
        if filters:
            body["filter"] = filters
        params: dict[str, Any] = {
            "includeSearchMeta": True,
            "semantic": semantic,
            "bestMatch": True,
        }
        if limit:
            params["limit"] = limit
        if include_retired:
            params["includeRetired"] = True
        if include_mappings:
            params["includeMappings"] = True
        if verbose:
            params["verbose"] = True
        if reranker:
            params["reranker"] = True

        result = self.post("/concepts/$match/", params=params, json=body)
        return self._normalize(result)

    def list_expansions(
        self,
        owner: str,
        collection: str,
        collection_version: str,
        owner_type: str = "orgs",
    ) -> dict:
        """List expansions for a collection version."""
        _validate_owner_type(owner_type)
        endpoint = f"/{owner_type}/{_segment(owner)}/collections/{_segment(collection)}/{_segment(collection_version)}/expansions/"
        return self._get_list(endpoint, params={"verbose": True})

    def get_expansion(
        self,
        owner: str,
        collection: str,
        owner_type: str = "orgs",
        collection_version: Optional[str] = None,
        expansion_id: Optional[str] = None,
    ) -> dict:
        """Get a specific or default expansion for a collection."""
        _validate_owner_type(owner_type)

        if expansion_id:
            if collection_version:
                endpoint = f"/{owner_type}/{_segment(owner)}/collections/{_segment(collection)}/{_segment(collection_version)}/expansions/{_segment(expansion_id)}/"
            else:
                endpoint = f"/{owner_type}/{_segment(owner)}/collections/{_segment(collection)}/expansions/{_segment(expansion_id)}/"
            return self.get(endpoint, params={"verbose": True})

        # Look up default expansion from collection version
        if collection_version:
            col_endpoint = f"/{owner_type}/{_segment(owner)}/collections/{_segment(collection)}/{_segment(collection_version)}/"
        else:
            col_endpoint = f"/{owner_type}/{_segment(owner)}/collections/{_segment(collection)}/"

        col_data = self.get(col_endpoint)
        expansion_url = col_data.get("expansion_url")
        if expansion_url:
            return self.get(expansion_url, params={"verbose": True})
        return {
            "message": "No default expansion configured for this collection version",
            "expansion_url": None,
        }

    def list_expansion_concepts(
        self,
        owner: str,
        collection: str,
        collection_version: str,
        expansion_id: Optional[str] = None,
        owner_type: str = "orgs",
        query: Optional[str] = None,
        limit: int = 20,
        page: int = 1,
    ) -> dict:
        """List the concepts in a collection version's expansion.

        Uses the version's default expansion when ``expansion_id`` is not given.
        """
        _validate_owner_type(owner_type)
        version_endpoint = f"/{owner_type}/{_segment(owner)}/collections/{_segment(collection)}/{_segment(collection_version)}/"
        if expansion_id:
            expansion_url = f"{version_endpoint}expansions/{_segment(expansion_id)}/"
        else:
            expansion_url = self.get(version_endpoint).get("expansion_url")
            if not expansion_url:
                raise APIError(
                    "This collection version has no default expansion", status_code=404
                )
        params: dict[str, Any] = {"limit": limit, "page": page}
        if query:
            params["q"] = query
        return self._get_list(f"{expansion_url.rstrip('/')}/concepts/", params=params)

    def changelog(
        self,
        repo_type: str,
        version1_url: str,
        version2_url: str,
        verbosity: int = 4,
        summary: int | None = None,
    ) -> dict:
        """What changed between two versions of a source or collection ($changelog).

        With ``summary=N``, OCL cuts each section to its first N rows and says how many it had in
        ``meta.summary``, so a large release's changelog stays small. A concept row whose own mapping
        changes were cut lists how many it had in ``mapping_counts``.

        Returns ``{"status": "pending", ...}`` while OCL is still computing it:
        HTTP 202 after OCL's 40-second wait, or 409 when it's already queued.
        """
        endpoint = f"/{_repo_type_stem(repo_type)}/$changelog/"
        params = {"verbosity": verbosity, **({"summary": summary} if summary else {})}
        response = self.request(
            "POST",
            endpoint,
            params=params,
            json={"version1": version1_url, "version2": version2_url},
            timeout=60.0,
        )
        if response.status_code == 202:
            return {"status": "pending", "task": response.json()}
        if response.status_code == 409:
            return {"status": "pending", "detail": "Already queued"}
        self._handle_error(response)
        return response.json()

    def list_collection_refs(
        self,
        owner: str,
        collection: str,
        owner_type: str = "orgs",
        collection_version: Optional[str] = None,
        limit: int = 20,
        page: int = 1,
    ) -> dict:
        """List references in a collection."""
        _validate_owner_type(owner_type)
        base = f"/{owner_type}/{_segment(owner)}/collections/{_segment(collection)}"
        if collection_version:
            base = f"{base}/{_segment(collection_version)}"
        endpoint = f"{base}/references/"
        return self._get_list(endpoint, params={"limit": limit, "page": page})

    def resolve_reference(self, *expressions: str, namespace: Optional[str] = None) -> dict:
        """Resolve references using $resolveReference."""
        params: dict[str, Any] = {}
        if namespace:
            params["namespace"] = namespace
        body = {"references": list(expressions)}
        return self.post("/$resolveReference/", json=body, params=params or None)

    # ── Write operations ─────────────────────────────────────────────

    def create_repo(
        self,
        owner: str,
        repo_id: str,
        name: str,
        owner_type: str = "orgs",
        repo_type: str = "source",
        description: Optional[str] = None,
        default_locale: Optional[str] = None,
        supported_locales: Optional[list[str]] = None,
        public_access: Optional[str] = None,
        source_type: Optional[str] = None,
        collection_type: Optional[str] = None,
        custom_validation_schema: Optional[str] = None,
        canonical_url: Optional[str] = None,
        extras: Optional[dict] = None,
    ) -> dict:
        """Create a new repository (source or collection)."""
        self._require_auth()
        _validate_owner_type(owner_type)
        stem = _repo_type_stem(repo_type)
        endpoint = f"/{owner_type}/{_segment(owner)}/{stem}/"

        body: dict[str, Any] = {"id": repo_id, "short_code": repo_id, "name": name}
        if description:
            body["description"] = description
        if default_locale:
            body["default_locale"] = default_locale
        if supported_locales:
            body["supported_locales"] = supported_locales
        elif repo_type == "source":
            body["supported_locales"] = ["en"]
        if public_access:
            body["public_access"] = public_access
        if source_type and repo_type == "source":
            body["source_type"] = source_type
        if collection_type and repo_type == "collection":
            body["collection_type"] = collection_type
        if custom_validation_schema:
            body["custom_validation_schema"] = custom_validation_schema
        if canonical_url:
            body["canonical_url"] = canonical_url
        if extras:
            body["extras"] = extras

        return self.post(endpoint, json=body)

    def update_repo(
        self,
        owner: str,
        repo: str,
        owner_type: str = "orgs",
        repo_type: str = "source",
        **fields: Any,
    ) -> dict:
        """Update a repository."""
        self._require_auth()
        endpoint = _build_repo_endpoint(owner_type, owner, repo_type, repo)
        body = {k: v for k, v in fields.items() if v is not None}
        return self.patch(endpoint, json=body)

    def create_repo_version(
        self,
        owner: str,
        repo: str,
        version_id: str,
        owner_type: str = "orgs",
        repo_type: str = "source",
        description: Optional[str] = None,
        released: Optional[bool] = None,
        match_algorithms: Optional[list[str]] = None,
    ) -> dict:
        """Create a new repository version (snapshot).

        Without match_algorithms, the server decides: a new source version is vectorized
        (``llm``) when the source's HEAD is.

        Without released, a source version is released and a collection version isn't. OCL
        releases a collection version that builds an expansion only once that's built: release
        it then with update_repo_version(..., released=True).
        """
        self._require_auth()
        endpoint = _build_repo_endpoint(owner_type, owner, repo_type, repo, suffix="versions/")
        if released is None:
            released = repo_type != "collection"
        body: dict[str, Any] = {"id": version_id, "released": released}
        if description:
            body["description"] = description
        if match_algorithms is not None:
            body["match_algorithms"] = match_algorithms
        return self.post(endpoint, json=body)

    def update_repo_version(
        self,
        owner: str,
        repo: str,
        version_id: str,
        owner_type: str = "orgs",
        repo_type: str = "source",
        **fields: Any,
    ) -> dict:
        """Update a repository version."""
        self._require_auth()
        _validate_owner_type(owner_type)
        stem = _repo_type_stem(repo_type)
        endpoint = f"/{owner_type}/{_segment(owner)}/{stem}/{_segment(repo)}/{_segment(version_id)}/"
        body = {k: v for k, v in fields.items() if v is not None}
        return self.patch(endpoint, json=body)

    def create_concept(
        self,
        owner: str,
        source: str,
        concept_id: str,
        concept_class: str,
        names: list[dict],
        owner_type: str = "orgs",
        datatype: Optional[str] = None,
        descriptions: Optional[list[dict]] = None,
        external_id: Optional[str] = None,
        extras: Optional[dict] = None,
    ) -> dict:
        """Create a new concept in a source."""
        self._require_auth()
        _validate_owner_type(owner_type)

        if not names:
            raise ValueError("At least one name is required")

        endpoint = f"/{owner_type}/{_segment(owner)}/sources/{_segment(source)}/concepts/"
        body: dict[str, Any] = {
            "id": concept_id,
            "concept_class": concept_class,
            "names": names,
        }
        if datatype:
            body["datatype"] = datatype
        if descriptions:
            body["descriptions"] = descriptions
        if external_id:
            body["external_id"] = external_id
        if extras:
            body["extras"] = extras

        return self.post(endpoint, json=body)

    def update_concept(
        self,
        owner: str,
        source: str,
        concept_id: str,
        owner_type: str = "orgs",
        update_comment: Optional[str] = None,
        **fields: Any,
    ) -> dict:
        """Update an existing concept."""
        self._require_auth()
        _validate_owner_type(owner_type)
        endpoint = f"/{owner_type}/{_segment(owner)}/sources/{_segment(source)}/concepts/{_segment(concept_id)}/"
        body = {k: v for k, v in fields.items() if v is not None}
        if update_comment:
            body["update_comment"] = update_comment
        return self.patch(endpoint, json=body)

    def retire_concept(
        self,
        owner: str,
        source: str,
        concept_id: str,
        owner_type: str = "orgs",
        update_comment: Optional[str] = None,
    ) -> dict:
        """Retire a concept (set retired=true)."""
        return self.update_concept(
            owner, source, concept_id,
            owner_type=owner_type,
            update_comment=update_comment,
            retired=True,
        )

    def delete_concept(
        self,
        owner: str,
        source: str,
        concept_id: str,
        owner_type: str = "orgs",
    ) -> dict:
        """Hard-delete a concept (?hardDelete=true). Requires staff token."""
        self._require_auth()
        _validate_owner_type(owner_type)
        endpoint = f"/{owner_type}/{_segment(owner)}/sources/{_segment(source)}/concepts/{_segment(concept_id)}/"
        return self.delete(endpoint, params={"hardDelete": "true"})

    def add_concept_name(
        self,
        owner: str,
        source: str,
        concept_id: str,
        name: str,
        locale: str,
        owner_type: str = "orgs",
        name_type: Optional[str] = None,
        locale_preferred: bool = False,
    ) -> dict:
        """Add a name/translation to a concept."""
        self._require_auth()
        _validate_owner_type(owner_type)
        endpoint = f"/{owner_type}/{_segment(owner)}/sources/{_segment(source)}/concepts/{_segment(concept_id)}/names/"
        body: dict[str, Any] = {"name": name, "locale": locale}
        if name_type:
            body["name_type"] = name_type
        if locale_preferred:
            body["locale_preferred"] = True
        return self.post(endpoint, json=body)

    def add_concept_description(
        self,
        owner: str,
        source: str,
        concept_id: str,
        description: str,
        locale: str,
        owner_type: str = "orgs",
        description_type: Optional[str] = None,
    ) -> dict:
        """Add a description to a concept."""
        self._require_auth()
        _validate_owner_type(owner_type)
        endpoint = f"/{owner_type}/{_segment(owner)}/sources/{_segment(source)}/concepts/{_segment(concept_id)}/descriptions/"
        body: dict[str, Any] = {"description": description, "locale": locale}
        if description_type:
            body["description_type"] = description_type
        return self.post(endpoint, json=body)

    def set_concept_extra(
        self,
        owner: str,
        source: str,
        concept_id: str,
        key: str,
        value: Any,
        owner_type: str = "orgs",
    ) -> dict:
        """Set a custom attribute on a concept."""
        self._require_auth()
        _validate_owner_type(owner_type)
        endpoint = f"/{owner_type}/{_segment(owner)}/sources/{_segment(source)}/concepts/{_segment(concept_id)}/extras/{_segment(key)}/"
        return self.put(endpoint, json={key: value})

    def delete_concept_extra(
        self,
        owner: str,
        source: str,
        concept_id: str,
        key: str,
        owner_type: str = "orgs",
    ) -> dict:
        """Delete a custom attribute from a concept."""
        self._require_auth()
        _validate_owner_type(owner_type)
        endpoint = f"/{owner_type}/{_segment(owner)}/sources/{_segment(source)}/concepts/{_segment(concept_id)}/extras/{_segment(key)}/"
        return self.delete(endpoint)

    def create_mapping(
        self,
        owner: str,
        source: str,
        map_type: str,
        owner_type: str = "orgs",
        from_concept_url: Optional[str] = None,
        from_source_url: Optional[str] = None,
        from_concept_code: Optional[str] = None,
        from_concept_name: Optional[str] = None,
        to_concept_url: Optional[str] = None,
        to_source_url: Optional[str] = None,
        to_concept_code: Optional[str] = None,
        to_concept_name: Optional[str] = None,
        external_id: Optional[str] = None,
        extras: Optional[dict] = None,
    ) -> dict:
        """Create a new mapping between concepts."""
        self._require_auth()
        _validate_owner_type(owner_type)

        if not from_concept_url and not (from_source_url and from_concept_code):
            raise ValueError("from_concept requires either from_concept_url or (from_source_url + from_concept_code)")
        if not to_concept_url and not (to_source_url and to_concept_code):
            raise ValueError("to_concept requires either to_concept_url or (to_source_url + to_concept_code)")

        endpoint = f"/{owner_type}/{_segment(owner)}/sources/{_segment(source)}/mappings/"
        body: dict[str, Any] = {"map_type": map_type}

        if from_concept_url:
            body["from_concept_url"] = from_concept_url
        else:
            body["from_source_url"] = from_source_url
            body["from_concept_code"] = from_concept_code
        if from_concept_name:
            body["from_concept_name"] = from_concept_name

        if to_concept_url:
            body["to_concept_url"] = to_concept_url
        else:
            body["to_source_url"] = to_source_url
            body["to_concept_code"] = to_concept_code
        if to_concept_name:
            body["to_concept_name"] = to_concept_name

        if external_id:
            body["external_id"] = external_id
        if extras:
            body["extras"] = extras

        return self.post(endpoint, json=body)

    def update_mapping(
        self,
        owner: str,
        source: str,
        mapping_id: str,
        owner_type: str = "orgs",
        update_comment: Optional[str] = None,
        **fields: Any,
    ) -> dict:
        """Update an existing mapping."""
        self._require_auth()
        _validate_owner_type(owner_type)
        endpoint = f"/{owner_type}/{_segment(owner)}/sources/{_segment(source)}/mappings/{_segment(mapping_id)}/"
        body = {k: v for k, v in fields.items() if v is not None}
        if update_comment:
            body["update_comment"] = update_comment
        return self.patch(endpoint, json=body)

    def retire_mapping(
        self,
        owner: str,
        source: str,
        mapping_id: str,
        owner_type: str = "orgs",
        update_comment: Optional[str] = None,
    ) -> dict:
        """Retire a mapping."""
        return self.update_mapping(
            owner, source, mapping_id,
            owner_type=owner_type,
            update_comment=update_comment,
            retired=True,
        )

    def delete_mapping(
        self,
        owner: str,
        source: str,
        mapping_id: str,
        owner_type: str = "orgs",
    ) -> dict:
        """Hard-delete a mapping (?hardDelete=true). Requires staff token."""
        self._require_auth()
        _validate_owner_type(owner_type)
        endpoint = f"/{owner_type}/{_segment(owner)}/sources/{_segment(source)}/mappings/{_segment(mapping_id)}/"
        return self.delete(endpoint, params={"hardDelete": "true"})

    def add_collection_ref(
        self,
        owner: str,
        collection: str,
        expressions: list[str],
        owner_type: str = "orgs",
        cascade: Optional[str] = None,
    ) -> dict:
        """Add references to a collection."""
        self._require_auth()
        _validate_owner_type(owner_type)
        endpoint = f"/{owner_type}/{_segment(owner)}/collections/{_segment(collection)}/references/"
        body: dict[str, Any] = {"data": {"expressions": expressions}}
        params: dict[str, Any] = {}
        if cascade:
            params["cascade"] = cascade
        return self.put(endpoint, json=body, params=params or None)

    def remove_collection_ref(
        self,
        owner: str,
        collection: str,
        expressions: list[str],
        owner_type: str = "orgs",
    ) -> dict:
        """Remove references from a collection."""
        self._require_auth()
        _validate_owner_type(owner_type)
        endpoint = f"/{owner_type}/{_segment(owner)}/collections/{_segment(collection)}/references/"
        # DELETE with body
        response = self.client.request(
            "DELETE", endpoint, json={"references": expressions}
        )
        self._handle_error(response)
        if response.status_code == 204:
            return {}
        return response.json()

    def create_expansion(
        self,
        owner: str,
        collection: str,
        version: str,
        owner_type: str = "orgs",
        **params: Any,
    ) -> dict:
        """Create/trigger an expansion for a collection version."""
        self._require_auth()
        _validate_owner_type(owner_type)
        endpoint = f"/{owner_type}/{_segment(owner)}/collections/{_segment(collection)}/{_segment(version)}/expansions/"
        body = {k: v for k, v in params.items() if v is not None}
        return self.post(endpoint, json=body or None)

    def clone(
        self,
        owner: str,
        dest_source: str,
        expressions: list[str],
        owner_type: str = "orgs",
        map_types: Optional[list[str]] = None,
        exclude_map_types: Optional[list[str]] = None,
        method: Optional[str] = None,
        cascade_levels: Optional[str] = None,
        cascade_hierarchy: bool = True,
        cascade_mappings: bool = True,
    ) -> dict:
        """Clone concepts using $clone operation."""
        self._require_auth()
        _validate_owner_type(owner_type)
        endpoint = f"/{owner_type}/{_segment(owner)}/sources/{_segment(dest_source)}/$clone/"

        body: dict[str, Any] = {"expressions": expressions}
        params: dict[str, Any] = {}
        if map_types:
            params["mapTypes"] = ",".join(map_types)
        if exclude_map_types:
            params["excludeMapTypes"] = ",".join(exclude_map_types)
        if method:
            params["method"] = method
        if cascade_levels:
            params["cascadeLevels"] = cascade_levels
        if not cascade_hierarchy:
            params["cascadeHierarchy"] = "false"
        if not cascade_mappings:
            params["cascadeMappings"] = "false"

        return self.post(endpoint, json=body, params=params or None)

    def set_repo_extra(
        self,
        owner: str,
        repo: str,
        key: str,
        value: Any,
        owner_type: str = "orgs",
        repo_type: str = "source",
    ) -> dict:
        """Set a custom attribute on a repository."""
        self._require_auth()
        endpoint = _build_repo_endpoint(owner_type, owner, repo_type, repo, suffix=f"extras/{_segment(key)}/")
        return self.put(endpoint, json={key: value})

    def delete_repo_extra(
        self,
        owner: str,
        repo: str,
        key: str,
        owner_type: str = "orgs",
        repo_type: str = "source",
    ) -> dict:
        """Delete a custom attribute from a repository."""
        self._require_auth()
        _validate_owner_type(owner_type)
        stem = _repo_type_stem(repo_type)
        return self.delete(f"/{owner_type}/{_segment(owner)}/{stem}/{_segment(repo)}/extras/{_segment(key)}/")

    def get_repo_extras(
        self,
        owner: str,
        repo: str,
        owner_type: str = "orgs",
        repo_type: str = "source",
    ) -> dict:
        """Get custom attributes for a repository."""
        endpoint = _build_repo_endpoint(owner_type, owner, repo_type, repo, suffix="extras/")
        return self.get(endpoint)

    def add_org_member(self, org: str, username: str) -> dict:
        """Add a member to an organization."""
        self._require_auth()
        return self.put(f"/orgs/{_segment(org)}/members/{_segment(username)}/")

    def remove_org_member(self, org: str, username: str) -> dict:
        """Remove a member from an organization."""
        self._require_auth()
        return self.delete(f"/orgs/{_segment(org)}/members/{_segment(username)}/")

    # ── Task operations ─────────────────────────────────────────────

    def list_tasks(
        self,
        state: Optional[str] = None,
        limit: int = 20,
        page: int = 1,
    ) -> dict:
        """List async tasks for the authenticated user."""
        self._require_auth()
        params: dict[str, Any] = {"limit": limit, "page": page}
        if state:
            params["state"] = state
        return self._get_list("/tasks/", params=params)

    def get_task(self, task_id: str) -> dict:
        """Get details of a specific task."""
        self._require_auth()
        return self.get(f"/tasks/{_segment(task_id)}/")

    # ── Organization CRUD ───────────────────────────────────────────

    def create_org(
        self,
        org_id: str,
        name: str,
        company: Optional[str] = None,
        website: Optional[str] = None,
        location: Optional[str] = None,
        public_access: str = "View",
        extras: Optional[dict] = None,
    ) -> dict:
        """Create a new organization."""
        self._require_auth()
        body: dict[str, Any] = {
            "id": org_id,
            "name": name,
            "public_access": public_access,
        }
        if company:
            body["company"] = company
        if website:
            body["website"] = website
        if location:
            body["location"] = location
        if extras:
            body["extras"] = extras
        return self.post("/orgs/", json=body)

    def delete_org(self, org: str) -> dict:
        """Delete an organization."""
        self._require_auth()
        return self.delete(f"/orgs/{_segment(org)}/")

    # ── Repository delete ───────────────────────────────────────────

    def delete_repo(
        self,
        owner: str,
        repo: str,
        owner_type: str = "orgs",
        repo_type: str = "source",
    ) -> dict:
        """Delete a repository (source or collection)."""
        self._require_auth()
        endpoint = _build_repo_endpoint(owner_type, owner, repo_type, repo)
        return self.delete(endpoint)

    # ── Bulk import ─────────────────────────────────────────────────

    def bulk_import(self, lines: list[dict], update_if_exists: bool = True) -> dict:
        """Submit a bulk import (JSON Lines format to /manage/bulkimport/)."""
        self._require_auth()
        if not lines:
            return {"message": "no references"}
        import json as _json
        body = "\n".join(_json.dumps(item, ensure_ascii=False) for item in lines) + "\n"
        params = {}
        if update_if_exists:
            params["update_if_exists"] = "true"
        self._log_request("POST", "/manage/bulkimport/", params)
        response = self.client.post(
            "/manage/bulkimport/",
            content=body.encode("utf-8"),
            headers={"Content-Type": "application/json"},
            params=params,
            timeout=120.0,
        )
        self._handle_error(response)
        try:
            return response.json()
        except Exception:
            return {"message": response.text}

    def get_bulk_import_status(self) -> list:
        """Get status of bulk import tasks."""
        self._require_auth()
        return self.get("/manage/bulkimport/")

    # ── Import (new /importers/bulk-import/ endpoint) ─────────────

    IMPORT_MIME_MAP = {
        ".json": "application/json",
        ".jsonl": "application/json",
        ".csv": "text/csv",
        ".zip": "application/zip",
    }

    def import_file(
        self,
        file_path: str,
        queue: str | None = None,
        update_if_exists: bool = True,
        parallel: int | None = None,
    ) -> dict:
        """Upload a file for bulk import via /importers/bulk-import/.

        Supports .json, .jsonl, .csv, and .zip (OCL export) files.
        The API handles format detection and conversion server-side.
        """
        import os

        self._require_auth()

        endpoint = "/importers/bulk-import/"
        if queue:
            endpoint = f"/importers/bulk-import/{_segment(queue)}/"

        params = {"update_if_exists": "true" if update_if_exists else "false"}

        filename = os.path.basename(file_path)
        ext = os.path.splitext(filename)[1].lower()
        mime = self.IMPORT_MIME_MAP.get(ext, "application/octet-stream")

        data = {}
        if parallel is not None:
            data["parallel"] = str(parallel)

        self._log_request("POST", endpoint, params)
        with open(file_path, "rb") as f:
            response = self.client.post(
                endpoint,
                files={"file": (filename, f, mime)},
                data=data or None,
                params=params,
                timeout=120.0,
            )
        self._handle_error(response)
        try:
            return response.json()
        except Exception:
            return {"message": response.text}

    def import_list(self, queue: str | None = None) -> Any:
        """List active/recent bulk imports."""
        self._require_auth()
        endpoint = "/importers/bulk-import/"
        if queue:
            endpoint = f"/importers/bulk-import/{_segment(queue)}/"
        return self.get(endpoint)

    def import_status(self, task_id: str) -> Any:
        """Get status of a specific bulk import task."""
        self._require_auth()
        return self.get("/importers/bulk-import/", params={"task": task_id})

    # ── Cascade concept fetching (for pruning) ──────────────────────

    def fetch_cascade_children(self, concept_url: str) -> set[str]:
        """Fetch child concept URLs via cascade for a given concept expression."""
        # The expression comes from data, so it may only name its own cascade endpoint.
        if "?" in concept_url or "#" in concept_url or any(
            part in (".", "..") for part in unquote(concept_url).split("/")
        ):
            return set()
        url = concept_url.rstrip("/") + "/cascade/"
        params = {
            "method": "sourcetoconcepts",
            "cascadeHierarchy": "true",
            "cascadeMappings": "true",
            "cascadeLevels": "*",
            "reverse": "false",
            "includeRetired": "false",
        }
        try:
            data = self.get(url, params=params)
        except (APIError, Exception):
            return set()
        entries = data.get("entry") or []
        if isinstance(entries, dict):
            entries = [entries]
        children: set[str] = set()
        parent = concept_url.rstrip("/") + "/"
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("type") != "Concept":
                continue
            child_url = entry.get("url", "").rstrip("/") + "/"
            if child_url and child_url != parent:
                children.add(child_url)
        return children

    # ── Exports ──────────────────────────────────────────────────────

    def _export_endpoint(
        self, owner: str, repo: str, version: str,
        owner_type: str, repo_type: str,
    ) -> str:
        # The version is required: without it the path would name a version called "export".
        return _build_repo_endpoint(
            owner_type, owner, repo_type, repo, suffix=f"{_segment(version)}/export/"
        )

    def export_status(
        self,
        owner: str,
        repo: str,
        version: str,
        owner_type: str = "orgs",
        repo_type: str = "source",
    ) -> dict:
        """Check export status for a repository version via HEAD request."""
        self._require_auth()
        endpoint = self._export_endpoint(owner, repo, version, owner_type, repo_type)
        response = self.request("HEAD", endpoint, timeout=45.0)
        code = response.status_code
        if code in (200, 302):
            filename = ""
            cd = response.headers.get("content-disposition", "")
            if "filename=" in cd:
                filename = cd.split("filename=", 1)[1].strip().strip('"')
            url = response.headers.get("location", "")
            return {"status": "ready", "status_code": code, "filename": filename, "url": url}
        elif code == 204:
            return {"status": "not_found", "status_code": 204}
        elif code == 208:
            return {"status": "processing", "status_code": 208}
        elif code == 404:
            raise APIError("Repository version not found", status_code=404)
        else:
            self._handle_error(response)
            return {"status": "unknown", "status_code": code}

    def export_create(
        self,
        owner: str,
        repo: str,
        version: str,
        owner_type: str = "orgs",
        repo_type: str = "source",
    ) -> dict:
        """Trigger export creation for a repository version."""
        self._require_auth()
        endpoint = self._export_endpoint(owner, repo, version, owner_type, repo_type)
        response = self.request("POST", endpoint, timeout=45.0)
        code = response.status_code
        if code == 202:
            return {"status": "accepted", "status_code": 202,
                    "message": "Export creation started"}
        elif code in (200, 303):
            return {"status": "already_exists", "status_code": code,
                    "message": "Export already exists"}
        elif code == 409:
            return {"status": "conflict", "status_code": 409,
                    "message": "Export is already being processed"}
        else:
            self._handle_error(response)
            return {"status": "unknown", "status_code": code}

    def export_delete(
        self,
        owner: str,
        repo: str,
        version: str,
        owner_type: str = "orgs",
        repo_type: str = "source",
    ) -> dict:
        """Delete an export for a repository version."""
        self._require_auth()
        endpoint = self._export_endpoint(owner, repo, version, owner_type, repo_type)
        response = self.request("DELETE", endpoint, timeout=30.0)
        if response.status_code == 204:
            return {"status": "deleted", "status_code": 204}
        elif response.status_code == 404:
            raise APIError("Export not found", status_code=404)
        else:
            self._handle_error(response)
            return {"status": "unknown", "status_code": response.status_code}

    def export_download(
        self,
        owner: str,
        repo: str,
        version: str,
        owner_type: str = "orgs",
        repo_type: str = "source",
    ) -> httpx.Response:
        """Download an export file. Returns the streaming response.

        The response has Content-Type: application/zip and a
        Content-Disposition header with the filename.
        Caller should consume and close the response.
        """
        self._require_auth()
        endpoint = self._export_endpoint(owner, repo, version, owner_type, repo_type)
        response = self.request("GET", endpoint, timeout=300.0)
        code = response.status_code
        if code == 200:
            return response
        elif code == 302:
            # API returns 302 redirect to S3 signed URL — follow it
            redirect_url = response.headers.get("location", "")
            if not redirect_url:
                raise APIError("Export redirect missing Location header", status_code=302)
            redirect_response = httpx.get(redirect_url, timeout=300.0)
            redirect_response.raise_for_status()
            return redirect_response
        elif code == 204:
            raise APIError(
                "Export does not exist. Use 'ocl repo export create' first.",
                status_code=204,
            )
        elif code == 208:
            raise APIError(
                "Export is still being processed. Try again shortly.",
                status_code=208,
            )
        elif code == 404:
            raise APIError("Repository version not found", status_code=404)
        else:
            self._handle_error(response)
            raise APIError(f"Unexpected status {code}", status_code=code)
