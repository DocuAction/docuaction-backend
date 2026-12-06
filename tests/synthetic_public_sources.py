"""SYNTHETIC stand-ins for the three public sources the test suite used to call live.

Not a test module (the name does not match `test_*.py`).

WHAT THIS IS
The connectors under `app/Tefca/` reach three public, key-less sources over
HTTPS with `httpx`:

    npiregistry.cms.hhs.gov   NPPES NPI Registry (also the legacy PECOS proxy)
    oig.hhs.gov               OIG LEIE exclusion list (one CSV download)
    data.cms.gov              CMS data API (provider enrolment datasets)

Tests that run the real pipeline therefore called those hosts from wherever the
suite ran. The answers changed with the sources' data and availability, so a
test could pass or fail without any change to the code under test.

`install()` wraps the one place every such request passes through -- httpx's own
network transport -- and answers requests for those three hosts in-process. The
application code is not changed and not patched: connectors, retry, rate limit,
parsing and fail-closed handling all run exactly as they do in production; only
the bytes that would have come off the wire are supplied here. Requests to any
other host are passed to the real transport untouched.

EVERYTHING SERVED HERE IS INVENTED
No response in this module was captured from a live source and no real provider
is described. Names carry the word SYNTHETIC, addresses do not exist, and the
identifiers are either the tests' own synthetic values or the placeholder NPIs
below. The SHAPES follow the sources' published formats (NPPES API v2.1 JSON,
the OIG `UPDATED.csv` header, the CMS data-API JSON array) because the
connectors parse those shapes.

DEFAULT ANSWERS (deterministic, the same in every process)
    NPPES     an NPI or organisation name that no test registered is answered
              with a well-formed "no match" (`result_count: 0`); a `number`
              that is not ten digits gets the registry's `Errors` body.
    OIG LEIE  a small synthetic exclusion list with the documented header.
    CMS       an empty JSON array for a dataset query (no enrolment record),
              `{"data": []}` for the resource listings.

A test that needs a different answer asks for the `synthetic_public_sources`
fixture (tests/conftest.py) and registers it: a found record, an excluded
party, CMS rows, or a fault (`http_error`, `malformed`, `errors_body`,
`timeout`). The fixture restores the defaults afterwards.
"""
from __future__ import annotations

import json
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs

import httpx

NPPES_HOST = "npiregistry.cms.hhs.gov"
OIG_HOST = "oig.hhs.gov"
CMS_HOST = "data.cms.gov"
HOSTS = (NPPES_HOST, OIG_HOST, CMS_HOST)

#: Marks every synthetic response, so a response can be told from a live one.
SYNTHETIC_HEADER = "x-docuaction-test-synthetic"

#: Placeholder NPIs used by the default exclusion list. Luhn-valid under the
#: 80840 prefix so the connectors' own gate accepts them; assigned to nobody by
#: this suite, and described only by the invented rows below.
SYNTHETIC_EXCLUDED_NPI = "1999999984"
SYNTHETIC_EXCLUDED_PERSON_NPI = "1999999976"

#: The column order of the OIG "UPDATED.csv" download.
LEIE_HEADER = ("LASTNAME", "FIRSTNAME", "MIDNAME", "BUSNAME", "GENERAL", "SPECIALTY",
               "UPIN", "NPI", "DOB", "ADDRESS", "CITY", "STATE", "ZIP", "EXCLTYPE",
               "EXCLDATE", "REINDATE", "WAIVERDATE", "WVRSTATE")

FAULTS = ("http_error", "malformed", "errors_body", "timeout")


def nppes_record(npi: str, *, organization_name: Optional[str] = "SYNTHETIC TEST ORGANIZATION",
                 first_name: str = "", last_name: str = "", status: str = "A",
                 enumeration_date: str = "2015-01-01", deactivation_date: Optional[str] = None,
                 reactivation_date: Optional[str] = None, taxonomy_code: str = "261QM1300X",
                 taxonomy_desc: str = "Clinic/Center, Multi-Specialty",
                 city: str = "TESTVILLE", state: str = "MA",
                 postal_code: str = "021010000") -> Dict[str, Any]:
    """One invented NPPES v2.1 `results[]` entry, shaped like the registry's."""
    organisation = bool(organization_name)
    basic: Dict[str, Any] = {"status": status, "enumeration_date": enumeration_date,
                             "last_updated": "2024-01-01"}
    if organisation:
        basic.update({"organization_name": organization_name, "organizational_subpart": "NO"})
    else:
        basic.update({"first_name": first_name or "SYNTHETIC", "last_name": last_name or "PERSON",
                      "credential": "MD", "sole_proprietor": "NO"})
    if deactivation_date:
        basic["deactivation_date"] = deactivation_date
    if reactivation_date:
        basic["reactivation_date"] = reactivation_date
    address = {"country_code": "US", "country_name": "United States",
               "address_1": "1 SYNTHETIC WAY", "city": city, "state": state,
               "postal_code": postal_code, "telephone_number": "555-555-0100"}
    return {
        "created_epoch": "1420070400000", "last_updated_epoch": "1704067200000",
        "enumeration_type": "NPI-2" if organisation else "NPI-1",
        "number": str(npi),
        "basic": basic,
        "addresses": [{**address, "address_purpose": "LOCATION", "address_type": "DOM"},
                      {**address, "address_purpose": "MAILING", "address_type": "DOM"}],
        "taxonomies": [{"code": taxonomy_code, "taxonomy_group": "", "desc": taxonomy_desc,
                        "state": state, "license": "", "primary": True}],
        "identifiers": [], "endpoints": [], "other_names": [], "practiceLocations": [],
    }


def leie_row(*, busname: str = "", lastname: str = "", firstname: str = "", npi: str = "0000000000",
             excltype: str = "1128a1", excldate: str = "20200101", reindate: str = "00000000",
             state: str = "MA") -> Dict[str, str]:
    """One invented exclusion-list row, in the OIG file's vocabulary."""
    row = {c: "" for c in LEIE_HEADER}
    row.update({"LASTNAME": lastname, "FIRSTNAME": firstname, "BUSNAME": busname,
                "GENERAL": "SYNTHETIC", "SPECIALTY": "SYNTHETIC", "NPI": npi,
                "ADDRESS": "1 SYNTHETIC WAY", "CITY": "TESTVILLE", "STATE": state,
                "ZIP": "02101", "EXCLTYPE": excltype, "EXCLDATE": excldate,
                "REINDATE": reindate, "WAIVERDATE": "00000000"})
    return row


def default_leie_rows() -> List[Dict[str, str]]:
    return [
        leie_row(busname="SYNTHETIC EXCLUDED ORGANIZATION ZZ-TEST", npi=SYNTHETIC_EXCLUDED_NPI),
        leie_row(lastname="SYNTHETICPERSON", firstname="EXCLUDED-ZZ-TEST",
                 npi=SYNTHETIC_EXCLUDED_PERSON_NPI, excltype="1128b4"),
        leie_row(busname="SYNTHETIC EXCLUDED SUPPLIER ZZ-TEST (NO NPI)"),
    ]


def leie_csv(rows: List[Dict[str, str]]) -> str:
    def cell(value: str) -> str:
        return '"' + str(value).replace('"', '""') + '"'
    lines = [",".join(cell(c) for c in LEIE_HEADER)]
    lines += [",".join(cell(r.get(c, "")) for c in LEIE_HEADER) for r in rows]
    return "\r\n".join(lines) + "\r\n"


class SyntheticPublicSources:
    """The in-process answers, and what a test may change about them."""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.reset()

    def reset(self) -> None:
        """Back to the documented defaults. `calls` is cleared too."""
        self.nppes_by_npi: Dict[str, Dict[str, Any]] = {}
        self.nppes_by_name: Dict[str, Dict[str, Any]] = {}
        #: Optional rule for NPIs nobody registered one by one: NPI -> record or None.
        self.nppes_resolver: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None
        self.leie_rows: List[Dict[str, str]] = default_leie_rows()
        self.leie_body: Optional[str] = None
        #: dataset id -> rows, or "*" for every dataset; a callable receives the filters.
        self.cms_rows: Dict[str, Any] = {}
        self.cms_resources: List[Dict[str, Any]] = []
        self._faults: Dict[str, Dict[str, Any]] = {}
        self.calls.clear()

    # -- what a test registers ------------------------------------------------

    def add_nppes(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """Make NPPES answer "found" for this record's NPI and organisation name."""
        self.nppes_by_npi[str(record["number"])] = record
        name = (record.get("basic") or {}).get("organization_name")
        if name:
            self.nppes_by_name[name.strip().upper()] = record
        return record

    def set_leie_rows(self, rows: List[Dict[str, str]]) -> None:
        """Replace the exclusion list. The connector caches the list for a day:
        call `forget_leie_cache()` as well if it may already have been loaded."""
        self.leie_rows = list(rows)

    def set_fault(self, host: str, fault: str, *, status: int = 503) -> None:
        """Make one host misbehave: `http_error` (status), `malformed` (a body
        that is not what the format promises), `errors_body` (NPPES's HTTP 200
        request-error body) or `timeout` (a transport timeout)."""
        assert host in HOSTS and fault in FAULTS, (host, fault)
        self._faults[host] = {"fault": fault, "status": status}

    def clear_fault(self, host: str) -> None:
        self._faults.pop(host, None)

    @staticmethod
    def forget_leie_cache() -> None:
        """Empty the connector's in-process exclusion-list cache (test hygiene
        only: the same thing a process restart does)."""
        from app.Tefca import connectors

        connectors._LEIE_CACHE.update(loaded_at=0.0, by_npi={}, by_name={}, row_count=0)

    def calls_to(self, host: str) -> List[Dict[str, Any]]:
        return [c for c in self.calls if c["host"] == host]

    # -- answering ------------------------------------------------------------

    def respond(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        params = {k: v[-1] for k, v in parse_qs(request.url.query.decode("ascii", "replace"),
                                                keep_blank_values=True).items()}
        self.calls.append({"host": host, "method": request.method, "path": request.url.path,
                           "params": params})
        fault = self._faults.get(host)
        if fault:
            if fault["fault"] == "timeout":
                raise httpx.ConnectTimeout("synthetic timeout (test fixture)", request=request)
            if fault["fault"] == "http_error":
                return self._text(request, fault["status"], "synthetic upstream error")
            if fault["fault"] == "malformed":
                return self._text(request, 200, "<html><body>synthetic maintenance page</body></html>",
                                  content_type="text/html")
            if fault["fault"] == "errors_body":
                return self._json(request, {"Errors": [{
                    "description": "synthetic request error", "field": "number", "number": "04"}]})
        if host == NPPES_HOST:
            return self._nppes(request, params)
        if host == OIG_HOST:
            return self._oig(request)
        return self._cms(request, params)

    def _nppes(self, request: httpx.Request, params: Dict[str, str]) -> httpx.Response:
        if not request.url.path.rstrip("/").endswith("/api"):
            return self._text(request, 404, "synthetic: not an NPPES API path")
        record = None
        if "number" in params:
            number = params["number"]
            if not (number.isdigit() and len(number) == 10):
                return self._json(request, {"Errors": [{
                    "description": "NPI must be 10 digits", "field": "number", "number": "04"}]})
            record = self.nppes_by_npi.get(number)
            if record is None and self.nppes_resolver is not None:
                record = self.nppes_resolver(number)
        elif "organization_name" in params:
            record = self.nppes_by_name.get(params["organization_name"].strip().upper())
        else:
            return self._json(request, {"Errors": [{
                "description": "No valid search criteria provided", "field": "", "number": "04"}]})
        results = [record] if record else []
        return self._json(request, {"result_count": len(results), "results": results})

    def _oig(self, request: httpx.Request) -> httpx.Response:
        if not request.url.path.lower().endswith("/updated.csv"):
            return self._text(request, 404, "synthetic: not the exclusion-list download")
        body = self.leie_body if self.leie_body is not None else leie_csv(self.leie_rows)
        if request.method == "HEAD":
            body = ""
        return self._text(request, 200, body, content_type="text/csv")

    def _cms(self, request: httpx.Request, params: Dict[str, str]) -> httpx.Response:
        parts = [p for p in request.url.path.split("/") if p]
        # /data-api/v1/dataset/{id}/data | /data-api/v1/dataset/{id}/resources
        # /data-api/v1/dataset-resources/{id}
        if len(parts) >= 4 and parts[:2] == ["data-api", "v1"]:
            if parts[2] == "dataset-resources":
                return self._json(request, {"data": list(self.cms_resources)})
            if parts[2] == "dataset" and len(parts) >= 5 and parts[4] == "resources":
                return self._json(request, {"data": list(self.cms_resources)})
            if parts[2] == "dataset" and len(parts) >= 5 and parts[4] == "data":
                rows = self.cms_rows.get(parts[3], self.cms_rows.get("*", []))
                if callable(rows):
                    filters = {k[len("filter["):-1]: v for k, v in params.items()
                               if k.startswith("filter[") and k.endswith("]")}
                    rows = rows(filters)
                if not isinstance(rows, (list, tuple)):
                    # A test asked for a body that is not the documented array.
                    return self._json(request, rows)
                rows = list(rows)
                offset = int(params.get("offset", "0") or 0)
                size = int(params.get("size", str(len(rows) or 1)) or 1)
                return self._json(request, rows[offset:offset + size],
                                  headers={"Last-Modified": "Mon, 01 Jan 2024 00:00:00 GMT"})
        return self._text(request, 404, "synthetic: path not served by the test fixture")

    @staticmethod
    def _json(request: httpx.Request, payload: Any, headers: Optional[Dict[str, str]] = None,
              status: int = 200) -> httpx.Response:
        return httpx.Response(status, request=request, content=json.dumps(payload).encode("utf-8"),
                              headers={"content-type": "application/json", SYNTHETIC_HEADER: "1",
                                       **(headers or {})})

    @staticmethod
    def _text(request: httpx.Request, status: int, body: str,
              content_type: str = "text/plain") -> httpx.Response:
        return httpx.Response(status, request=request, content=body.encode("utf-8"),
                              headers={"content-type": f"{content_type}; charset=utf-8",
                                       SYNTHETIC_HEADER: "1"})


#: One controller per process; the conftest fixture hands it to tests.
SOURCES = SyntheticPublicSources()


def install(monkeypatch) -> SyntheticPublicSources:
    """Answer the three hosts in-process for as long as `monkeypatch` lives.

    Wraps httpx's network transports (async and sync). A client built with an
    explicit `transport=` (httpx.MockTransport, ASGITransport, the FastAPI
    TestClient) never reaches these methods and is unaffected.
    """
    real_async: Callable = httpx.AsyncHTTPTransport.handle_async_request
    real_sync: Callable = httpx.HTTPTransport.handle_request

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.host in HOSTS:
            return SOURCES.respond(request)
        return await real_async(self, request)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.host in HOSTS:
            return SOURCES.respond(request)
        return real_sync(self, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle_async_request)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle_request)
    return SOURCES
