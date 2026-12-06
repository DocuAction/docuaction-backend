"""Legacy USPS connector: XML is parsed with defusedxml only (Bandit B314, 2026-12-05).

All responses are CONTROLLED (an injected opener). No test calls USPS.
"""
from __future__ import annotations

import builtins
import pathlib
import sys
from contextlib import contextmanager

import pytest

from app.tefca_registry import usps_connector as uc
from app.tefca_registry.usps_connector import USPSConnector

USER_ID = "USERID-DO-NOT-LOG-778"
VALID_XML = """<?xml version="1.0"?>
<AddressValidateResponse><Address ID="0">
  <Address2>123 MAIN ST STE 400</Address2>
  <City>SPRINGFIELD</City><State>IL</State>
  <Zip5>62704</Zip5><Zip4>1234</Zip4>
</Address></AddressValidateResponse>"""
# An internal entity that expands into the address. The stdlib parser expands
# it; defusedxml refuses the document.
ENTITY_XML = """<?xml version="1.0"?>
<!DOCTYPE r [<!ENTITY a "62704"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]>
<AddressValidateResponse><Address ID="0">
  <Address2>1 PLANTED WAY &b;</Address2>
  <City>SPRINGFIELD</City><State>IL</State><Zip5>&a;</Zip5>
</Address></AddressValidateResponse>"""


def _opener(body):
    @contextmanager
    def open_url(url, timeout=None):
        class R:
            def read(self):
                return body.encode()
        yield R()
    return open_url


@pytest.fixture(autouse=True)
def _clean():
    uc._reset_for_tests()
    yield
    uc._reset_for_tests()


def _verify(body):
    return USPSConnector(user_id=USER_ID).verify(
        "123 Main St Suite 400", city="Springfield", state="IL", _opener=_opener(body))


def test_a_normal_response_is_still_parsed():
    r = _verify(VALID_XML)
    assert r.verified is True and r.source == "usps" and r.zip5 == "62704"


def test_a_document_with_entities_is_refused_not_expanded():
    r = _verify(ENTITY_XML)
    assert r.verified is False and r.source == "fallback"
    assert r.reason == "unparseable USPS response"
    assert "PLANTED" not in r.standardized


def test_without_defusedxml_nothing_is_parsed_and_the_result_is_unverified(monkeypatch, caplog):
    real_import = builtins.__import__

    def no_defusedxml(name, *args, **kwargs):
        if name == "defusedxml" or name.startswith("defusedxml."):
            raise ImportError("No module named 'defusedxml'")
        return real_import(name, *args, **kwargs)

    for loaded in [m for m in sys.modules if m == "defusedxml" or m.startswith("defusedxml.")]:
        monkeypatch.delitem(sys.modules, loaded)
    monkeypatch.setattr(builtins, "__import__", no_defusedxml)

    with caplog.at_level("DEBUG"):
        r = _verify(VALID_XML)                       # a perfectly good response

    assert r.verified is False and r.source == "fallback"      # fail closed, no stdlib parse
    assert r.reason == "XML parser unavailable"
    assert r.zip4 == ""                                         # nothing was taken from the body
    errors = [rec for rec in caplog.records if rec.levelname == "ERROR"]
    assert len(errors) == 1 and "defusedxml" in errors[0].getMessage()
    assert USER_ID not in caplog.text
    assert "AddressValidateResponse" not in caplog.text and "STE 400" not in caplog.text


def test_the_module_has_no_stdlib_xml_parser():
    source = pathlib.Path(uc.__file__).read_text(encoding="utf-8")
    assert "import xml.etree" not in source and "from xml" not in source
    assert "from defusedxml import ElementTree" in source
