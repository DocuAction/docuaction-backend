"""The real connectors, driven through the SYNTHETIC public-source fixtures.

Two things are proven here, with no network and no database:

1. The fixture mechanism (tests/synthetic_public_sources.py) really answers the
   three public hosts in-process: a connector call completes although name
   resolution for those hosts is made to fail.
2. Each connector reads every kind of answer the way its contract says: a
   found record, an affirmative "no match", an upstream error, and a body that
   is not what the format promises. The fail-closed cases matter most: an error
   or a malformed body must be UNAVAILABLE, never a clean "not found" or
   "not excluded".

All data is invented (see the fixture module). Nothing here was captured from a
live source.
"""
from __future__ import annotations

import socket

import pytest

import synthetic_public_sources as sps

pytestmark = pytest.mark.asyncio

#: Luhn-valid placeholder NPIs used only by this file.
NPI_FOUND = "1999999901"
NPI_DEACTIVATED = "1999999919"
NPI_UNKNOWN = "1999999927"
NPI_ENROLLED = "1999999935"


@pytest.fixture
def sources(synthetic_public_sources, monkeypatch):
    """The controller, with a cold exclusion-list cache, pacing state that does
    not carry over from other tests, and name resolution for the three hosts
    turned into a failure: if a request left the process, the test would fail."""
    from app.Tefca import connectors

    real_getaddrinfo = socket.getaddrinfo

    def no_public_source_lookup(host, *args, **kwargs):
        name = host.decode("ascii", "replace") if isinstance(host, bytes) else str(host)
        assert name not in sps.HOSTS, f"a request for {name} left the process"
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", no_public_source_lookup)
    monkeypatch.setattr(connectors, "_RATE_LIMITERS", {})
    synthetic_public_sources.forget_leie_cache()
    return synthetic_public_sources


# ── NPPES ────────────────────────────────────────────────────────────────────

async def test_nppes_found_record_is_shaped_from_the_registry_answer(sources):
    from app.Tefca.connectors import NPPESConnector

    sources.add_nppes(sps.nppes_record(NPI_FOUND, organization_name="SYNTHETIC FOUND CLINIC"))
    result = await NPPESConnector().lookup_by_npi(NPI_FOUND)

    assert result.success is True
    assert result.data["found"] is True
    assert result.data["npi"] == NPI_FOUND
    assert result.data["legal_name"] == "SYNTHETIC FOUND CLINIC"
    assert result.data["enumeration_type"] == "NPI-2"
    assert result.data["status"] == "ACTIVE" and result.data["npi_active"] is True
    assert result.data["taxonomy_code"] == "261QM1300X"
    assert result.response_hash
    assert sources.calls_to(sps.NPPES_HOST)[-1]["params"]["number"] == NPI_FOUND


async def test_nppes_deactivated_record_is_reported_deactivated(sources):
    from app.Tefca.connectors import NPPESConnector

    sources.add_nppes(sps.nppes_record(NPI_DEACTIVATED, status="D", deactivation_date="2023-06-30"))
    result = await NPPESConnector().lookup_by_npi(NPI_DEACTIVATED)

    assert result.success is True and result.data["found"] is True
    assert result.data["status"] == "DEACTIVATED" and result.data["npi_active"] is False
    assert result.data["deactivation_date"] == "2023-06-30"


async def test_nppes_no_match_is_an_affirmative_not_found(sources):
    from app.Tefca.connectors import NPPESConnector

    result = await NPPESConnector().lookup_by_npi(NPI_UNKNOWN)

    assert result.success is True
    assert result.data == {"found": False, "npi": NPI_UNKNOWN}


async def test_nppes_lookup_by_name_found_and_not_found(sources):
    from app.Tefca.connectors import NPPESConnector

    sources.add_nppes(sps.nppes_record(NPI_FOUND, organization_name="SYNTHETIC FOUND CLINIC"))
    found = await NPPESConnector().lookup_by_name("Synthetic Found Clinic")
    missing = await NPPESConnector().lookup_by_name("SYNTHETIC NOBODY REGISTERED THIS")

    assert found.success is True and found.data["npi"] == NPI_FOUND
    assert missing.success is True and missing.data["found"] is False


@pytest.mark.parametrize("fault, reason", [
    ("errors_body", "npi_registry_request_error"),
    ("malformed", ""),                 # an HTML page: not JSON at all
])
async def test_nppes_http_200_that_is_not_a_lookup_result_is_unavailable(sources, fault, reason):
    from app.Tefca.connectors import NPPESConnector

    sources.add_nppes(sps.nppes_record(NPI_FOUND))
    sources.set_fault(sps.NPPES_HOST, fault)
    result = await NPPESConnector().lookup_by_npi(NPI_FOUND)

    assert result.success is False, "an HTTP 200 without a results list is never an answer"
    assert result.data is None
    assert reason in (result.error or "")


async def test_nppes_terminal_http_error_is_unavailable_not_not_found(sources):
    from app.Tefca.connectors import NPPESConnector

    sources.set_fault(sps.NPPES_HOST, "http_error", status=403)
    result = await NPPESConnector().lookup_by_npi(NPI_UNKNOWN)

    assert result.success is False and result.data is None
    assert "403" in result.error


async def test_nppes_server_error_is_retried_then_unavailable(sources):
    from app.Tefca.connectors import RETRY_ATTEMPTS, NPPESConnector

    sources.set_fault(sps.NPPES_HOST, "http_error", status=503)
    result = await NPPESConnector().lookup_by_npi(NPI_UNKNOWN)

    assert result.success is False and result.data is None
    assert len(sources.calls_to(sps.NPPES_HOST)) == RETRY_ATTEMPTS


async def test_legacy_pecos_proxy_reads_the_same_registry_answer(sources):
    from app.Tefca.connectors import PECOSConnector

    sources.add_nppes(sps.nppes_record(NPI_FOUND, organization_name="SYNTHETIC FOUND CLINIC",
                                       city="TESTVILLE", state="MA"))
    found = await PECOSConnector().lookup_by_npi(NPI_FOUND)
    missing = await PECOSConnector().lookup_by_npi(NPI_UNKNOWN)

    assert found.success is True and found.data["found"] is True
    assert found.data["provider_name"] == "SYNTHETIC FOUND CLINIC"
    assert (found.data["city"], found.data["state"]) == ("TESTVILLE", "MA")
    assert found.data["payment_suspension"] is None, "never a fabricated clean value"
    assert missing.success is True and missing.data["found"] is False


# ── OIG LEIE ─────────────────────────────────────────────────────────────────

async def test_leie_excluded_and_clean_npi(sources):
    from app.Tefca.connectors import OIGLEIEConnector

    excluded = await OIGLEIEConnector().lookup_by_npi(sps.SYNTHETIC_EXCLUDED_NPI)
    clean = await OIGLEIEConnector().lookup_by_npi(NPI_UNKNOWN)

    assert excluded.success is True and excluded.data["excluded"] is True
    assert excluded.data["exclusion_type"] == "1128a1"
    assert excluded.data["exclusion_date"] == "20200101"
    assert clean.success is True and clean.data["excluded"] is False
    assert clean.data["list_rows_searched"] == len(sps.default_leie_rows())
    assert len(sources.calls_to(sps.OIG_HOST)) == 1, "one download serves both lookups"


async def test_leie_reinstated_party_is_historical_not_excluded(sources):
    from app.Tefca.connectors import OIGLEIEConnector

    sources.set_leie_rows([sps.leie_row(busname="SYNTHETIC REINSTATED ORG ZZ-TEST",
                                        npi=NPI_FOUND, reindate="20220101")])
    result = await OIGLEIEConnector().lookup_by_npi(NPI_FOUND)

    assert result.success is True
    assert result.data["excluded"] is False and result.data["exclusion_found"] is True
    assert result.data["reinstatement_date"] == "20220101"


@pytest.mark.parametrize("body", [
    "<html><body>synthetic maintenance page</body></html>",       # not the list at all
    '"LASTNAME","FIRSTNAME"\r\n"SYNTHETIC","ROW"\r\n',             # required columns missing
    sps.leie_csv([]),                                              # header only, no rows
    sps.leie_csv(sps.default_leie_rows()) + '"SYNTHETIC","TRUNCATED"\r\n',   # short final row
])
async def test_a_body_that_is_not_the_exclusion_list_is_unavailable_never_clean(sources, body):
    from app.Tefca.connectors import OIGLEIEConnector

    sources.leie_body = body
    result = await OIGLEIEConnector().lookup_by_npi(NPI_UNKNOWN)

    assert result.success is False and result.data is None
    assert "unavailable" in result.error


async def test_leie_http_error_is_unavailable(sources):
    from app.Tefca.connectors import OIGLEIEConnector

    sources.set_fault(sps.OIG_HOST, "http_error", status=503)
    result = await OIGLEIEConnector().lookup_by_npi(NPI_UNKNOWN)

    assert result.success is False and result.data is None


# ── CMS data API ─────────────────────────────────────────────────────────────

async def test_cms_enrollment_found_and_not_found(sources):
    from app.Tefca.cms_ppef import PPEFEnrollmentConnector

    def rows(filters):
        if filters.get("NPI") != NPI_ENROLLED:
            return []
        return [{"NPI": NPI_ENROLLED, "ENRLMT_ID": "O20990101000001", "PECOS_ASCT_CNTL_ID": "9999999901",
                 "MULTIPLE_NPI_FLAG": "N", "PROVIDER_TYPE_CD": "00-99",
                 "PROVIDER_TYPE_DESC": "SYNTHETIC PROVIDER TYPE", "STATE_CD": "MA",
                 "ORG_NAME": "SYNTHETIC ENROLLED ORGANIZATION", "FIRST_NAME": "", "MDL_NAME": "",
                 "LAST_NAME": ""}]

    sources.cms_rows["*"] = rows
    found = await PPEFEnrollmentConnector().lookup_by_npi(NPI_ENROLLED)
    missing = await PPEFEnrollmentConnector().lookup_by_npi(NPI_UNKNOWN)

    assert found.success is True and found.data["found"] is True
    assert found.data["record_count"] == 1
    assert found.data["enrollment_ids"] == ["O20990101000001"]
    assert found.data["multiple_npi_flag"] == "N"
    assert missing.success is True and missing.data["found"] is False
    assert missing.data["records"] == [] and missing.data["multiple_npi_flag"] is None
    assert sources.calls_to(sps.CMS_HOST)[0]["params"]["filter[NPI]"] == NPI_ENROLLED


@pytest.mark.parametrize("fault, status", [("http_error", 403), ("malformed", 200)])
async def test_cms_error_or_malformed_body_is_unavailable_not_a_non_match(sources, fault, status):
    from app.Tefca.cms_ppef import CMSRevocationConnector, PPEFEnrollmentConnector

    sources.set_fault(sps.CMS_HOST, fault, status=status)
    for connector in (PPEFEnrollmentConnector(), CMSRevocationConnector()):
        result = await connector.lookup_by_npi(NPI_ENROLLED)
        assert result.success is False and result.data is None, connector.SOURCE_NAME


async def test_cms_object_instead_of_array_is_unavailable(sources):
    from app.Tefca.cms_ppef import PPEFEnrollmentConnector

    sources.cms_rows["*"] = lambda filters: {"message": "synthetic: not an array"}
    result = await PPEFEnrollmentConnector().lookup_by_npi(NPI_ENROLLED)

    assert result.success is False and "malformed_response" in result.error


# ── the mechanism itself ─────────────────────────────────────────────────────

async def test_every_response_is_marked_synthetic_and_health_probes_answer(sources):
    import httpx

    from app.Tefca.connectors import NPPESConnector, OIGLEIEConnector

    async with httpx.AsyncClient() as client:
        for url in ("https://npiregistry.cms.hhs.gov/api/?number=1999999927&version=2.1",
                    "https://oig.hhs.gov/exclusions/downloadables/UPDATED.csv",
                    "https://data.cms.gov/data-api/v1/dataset/synthetic-dataset/data?size=1"):
            response = await client.get(url)
            assert response.status_code == 200, url
            assert response.headers[sps.SYNTHETIC_HEADER] == "1", url
    assert await NPPESConnector().probe() is True
    assert await OIGLEIEConnector().probe() is True


async def test_the_fixture_restores_its_defaults(sources):
    sources.add_nppes(sps.nppes_record(NPI_FOUND))
    sources.set_fault(sps.CMS_HOST, "http_error")
    sources.reset()

    assert sources.nppes_by_npi == {} and sources.calls == []
    assert sources.leie_rows == sps.default_leie_rows()
    assert sources.respond.__self__ is sps.SOURCES
