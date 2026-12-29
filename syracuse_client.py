"""Sage X3 Syracuse Classic SOAP Web Services client (CAdxWebServiceXmlCC).

Pure httpx + xml.etree.ElementTree implementation (no extra heavy dependencies).
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse
from xml.sax.saxutils import escape

import httpx

WSDL_PATH = "/soap-wsdl/syracuse/collaboration/syracuse/CAdxWebServiceXmlCC?wsdl"
SOAP_PATH = "/soap-generic/syracuse/collaboration/syracuse/CAdxWebServiceXmlCC"


def normalize_base_url(raw_url: str) -> str:
    """Keep only scheme://host[:port] even if user pastes full /syracuse-main/... URL."""
    s = raw_url.strip()
    parsed = urlparse(s)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return s.rstrip("/")


@dataclass(frozen=True)
class SyracuseConfig:
    base_url: str
    pool_alias: str
    username: str
    password: str
    lang: str = "ENG"
    verify_ssl: bool = True
    timeout: float = 30.0

    @property
    def wsdl_url(self) -> str:
        return normalize_base_url(self.base_url) + WSDL_PATH

    @property
    def soap_url(self) -> str:
        return normalize_base_url(self.base_url) + SOAP_PATH


def _call_context_xml(cfg: SyracuseConfig) -> str:
    return (
        "<callContext xsi:type=\"wss:CAdxCallContext\">"
        f"<codeLang xsi:type=\"xsd:string\">{escape(cfg.lang)}</codeLang>"
        f"<poolAlias xsi:type=\"xsd:string\">{escape(cfg.pool_alias)}</poolAlias>"
        "<poolId xsi:type=\"xsd:string\"></poolId>"
        "<requestConfig xsi:type=\"xsd:string\">adxwss.trace.on=off&amp;adxwss.beautify=false</requestConfig>"
        "</callContext>"
    )


def _keys_xml(object_keys: list[dict[str, str]] | None) -> str:
    if not object_keys:
        return "<objectKeys xsi:type=\"wss:ArrayOfCAdxParamKeyValue\" soapenc:arrayType=\"wss:CAdxParamKeyValue[0]\"/>"
    items = []
    for k in object_keys:
        key_name = escape(str(k.get("key", "")).strip())
        val = escape(str(k.get("value", "")))
        items.append(
            "<item xsi:type=\"wss:CAdxParamKeyValue\">"
            f"<key xsi:type=\"xsd:string\">{key_name}</key>"
            f"<value xsi:type=\"xsd:string\">{val}</value>"
            "</item>"
        )
    return (
        f"<objectKeys xsi:type=\"wss:ArrayOfCAdxParamKeyValue\" "
        f"soapenc:arrayType=\"wss:CAdxParamKeyValue[{len(items)}]\">{''.join(items)}</objectKeys>"
    )


def _envelope(body_xml: str) -> str:
    return (
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>"
        "<soapenv:Envelope "
        "xmlns:xsi=\"http://www.w3.org/2001/XMLSchema-instance\" "
        "xmlns:xsd=\"http://www.w3.org/2001/XMLSchema\" "
        "xmlns:soapenc=\"http://schemas.xmlsoap.org/soap/encoding/\" "
        "xmlns:soapenv=\"http://schemas.xmlsoap.org/soap/envelope/\" "
        "xmlns:wss=\"http://www.adonix.com/WSS\">"
        "<soapenv:Header/>"
        f"<soapenv:Body>{body_xml}</soapenv:Body>"
        "</soapenv:Envelope>"
    )


def _local_tag(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _parse_x3_xml_records(xml_text: str) -> list[dict[str, str]]:
    """Parse Sage X3 RESULT/LIN XML payload into flat dictionaries."""
    if not xml_text or not xml_text.strip():
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return [{"raw_xml": xml_text[:2000]}]

    records: list[dict[str, str]] = []
    # For query(): <RESULT><LIN><FLD NAME="...">val</FLD></LIN></RESULT>
    for lin in root.iter():
        if _local_tag(lin.tag) == "LIN":
            row: dict[str, str] = {}
            for fld in lin:
                if _local_tag(fld.tag) == "FLD":
                    name = fld.attrib.get("NAME") or fld.attrib.get("name") or "FIELD"
                    row[name] = (fld.text or "").strip()
            if row:
                records.append(row)
    if records:
        return records

    # For read(): <RESULT><GRP ID="..."><FLD NAME="...">val</FLD></GRP></RESULT>
    flat: dict[str, str] = {}
    for elem in root.iter():
        if _local_tag(elem.tag) == "FLD":
            name = elem.attrib.get("NAME") or elem.attrib.get("name") or "FIELD"
            if name not in flat:
                flat[name] = (elem.text or "").strip()
    return [flat] if flat else [{"raw_xml": xml_text[:2000]}]


def _parse_soap_result(resp_text: str) -> dict[str, Any]:
    root = ET.fromstring(resp_text)
    status = None
    result_xml = ""
    messages: list[str] = []
    fault = ""

    for elem in root.iter():
        tag = _local_tag(elem.tag)
        if tag == "faultstring" and elem.text:
            fault = elem.text.strip()
        elif tag == "status" and elem.text and status is None:
            try:
                status = int(elem.text.strip())
            except ValueError:
                status = elem.text.strip()
        elif tag == "resultXml" and elem.text:
            result_xml = elem.text
        elif tag == "message" and elem.text:
            messages.append(elem.text.strip())

    if fault:
        raise RuntimeError(f"Syracuse SOAP fault: {fault}")

    return {
        "status": status,
        "ok": status == 1,
        "messages": messages,
        "records": _parse_x3_xml_records(result_xml),
        "result_xml": result_xml,
    }


def _post_soap(cfg: SyracuseConfig, body_xml: str, soap_action: str) -> dict[str, Any]:
    headers = {
        "Content-Type": "text/xml; charset=utf-8",
        "SOAPAction": soap_action,
    }
    auth = (cfg.username, cfg.password) if cfg.username else None
    with httpx.Client(timeout=cfg.timeout, verify=cfg.verify_ssl, follow_redirects=True) as client:
        resp = client.post(cfg.soap_url, content=_envelope(body_xml).encode("utf-8"), headers=headers, auth=auth)
        if resp.status_code >= 400:
            raise RuntimeError(f"Syracuse HTTP {resp.status_code}: {resp.text[:400]}")
        return _parse_soap_result(resp.text)


def test_connection(cfg: SyracuseConfig) -> tuple[bool, str]:
    """Verify Syracuse WSDL is reachable and credentials are accepted."""
    auth = (cfg.username, cfg.password) if cfg.username else None
    try:
        with httpx.Client(timeout=15.0, verify=cfg.verify_ssl, follow_redirects=True) as client:
            resp = client.get(cfg.wsdl_url, auth=auth)
            if resp.status_code == 401:
                return False, "Authentication failed (HTTP 401). Check Syracuse username/password."
            if resp.status_code >= 400:
                return False, f"Syracuse returned HTTP {resp.status_code} at {cfg.wsdl_url}"
            if "CAdxWebServiceXmlCC" not in resp.text and "definitions" not in resp.text:
                return False, "Reached URL, but response is not a valid Syracuse SOAP WSDL."
            return True, "Connected to Syracuse SOAP WSDL"
    except Exception as exc:
        return False, str(exc)


def soap_query(
    cfg: SyracuseConfig,
    public_name: str,
    *,
    object_keys: list[dict[str, str]] | None = None,
    list_size: int = 25,
) -> dict[str, Any]:
    cap = max(1, min(int(list_size), 200))
    body = (
        "<wss:query soapenv:encodingStyle=\"http://schemas.xmlsoap.org/soap/encoding/\">"
        f"{_call_context_xml(cfg)}"
        f"<publicName xsi:type=\"xsd:string\">{escape(public_name.strip().upper())}</publicName>"
        f"{_keys_xml(object_keys)}"
        f"<listSize xsi:type=\"xsd:int\">{cap}</listSize>"
        "</wss:query>"
    )
    return _post_soap(cfg, body, "query")


def soap_read(
    cfg: SyracuseConfig,
    public_name: str,
    object_keys: list[dict[str, str]],
) -> dict[str, Any]:
    body = (
        "<wss:read soapenv:encodingStyle=\"http://schemas.xmlsoap.org/soap/encoding/\">"
        f"{_call_context_xml(cfg)}"
        f"<publicName xsi:type=\"xsd:string\">{escape(public_name.strip().upper())}</publicName>"
        f"{_keys_xml(object_keys)}"
        "</wss:read>"
    )
    return _post_soap(cfg, body, "read")


def soap_save(
    cfg: SyracuseConfig,
    public_name: str,
    object_xml: str,
) -> dict[str, Any]:
    body = (
        "<wss:save soapenv:encodingStyle=\"http://schemas.xmlsoap.org/soap/encoding/\">"
        f"{_call_context_xml(cfg)}"
        f"<publicName xsi:type=\"xsd:string\">{escape(public_name.strip().upper())}</publicName>"
        f"<objectXml xsi:type=\"xsd:string\">{escape(object_xml)}</objectXml>"
        "</wss:save>"
    )
    return _post_soap(cfg, body, "save")


def soap_run(
    cfg: SyracuseConfig,
    public_name: str,
    input_xml: str,
) -> dict[str, Any]:
    """Call a published Sage X3 Classic SOAP Subprogram via CAdxWebServiceXmlCC.run."""
    body = (
        "<wss:run soapenv:encodingStyle=\"http://schemas.xmlsoap.org/soap/encoding/\">"
        f"{_call_context_xml(cfg)}"
        f"<publicName xsi:type=\"xsd:string\">{escape(public_name.strip().upper())}</publicName>"
        f"<inputXml xsi:type=\"xsd:string\">{escape(input_xml)}</inputXml>"
        "</wss:run>"
    )
    return _post_soap(cfg, body, "run")


def build_copilot_query_xml(
    table: str,
    fields: str,
    where: str = "",
    order_by: str = "",
    max_rows: int = 50,
) -> str:
    cap = max(1, min(int(max_rows), 200))
    return (
        "<PARAM>"
        "<GRP ID=\"GRP1\">"
        f"<FLD NAME=\"I_TABLE\">{escape(table.strip().upper())}</FLD>"
        f"<FLD NAME=\"I_FIELDS\">{escape(fields.strip())}</FLD>"
        f"<FLD NAME=\"I_WHERE\">{escape(where.strip())}</FLD>"
        f"<FLD NAME=\"I_ORDER\">{escape(order_by.strip())}</FLD>"
        f"<FLD NAME=\"I_MAXROWS\">{cap}</FLD>"
        "</GRP>"
        "</PARAM>"
    )


def build_copilot_sql_xml(sql: str, max_rows: int = 100) -> str:
    """Wrap any read-only SQL query so SQL Server returns 1 JSON object per row (VARCHAR(250))."""
    cap = max(1, min(int(max_rows), 200))
    cleaned = sql.strip().rstrip(";").strip()
    wrapped = (
        f"SELECT TOP ({cap}) "
        "CAST((SELECT _R.* FOR JSON PATH, WITHOUT_ARRAY_WRAPPER) AS VARCHAR(250)) AS ROW_JSON "
        f"FROM ({cleaned}) AS _R"
    )
    return (
        "<PARAM>"
        "<GRP ID=\"GRP1\">"
        f"<FLD NAME=\"I_SQL\">{escape(wrapped)}</FLD>"
        f"<FLD NAME=\"I_MAXROWS\">{cap}</FLD>"
        "</GRP>"
        "</PARAM>"
    )


def build_copilot_4gl_xml(script_name: str, action: str = "READ") -> str:
    """Build XML payload for ZCOPILOT_4 (live read-only TRT/.src script reader)."""
    return (
        "<PARAM>"
        "<GRP ID=\"GRP1\">"
        f"<FLD NAME=\"I_ACTION\">{escape(action.strip().upper())}</FLD>"
        f"<FLD NAME=\"I_NAME\">{escape(script_name.strip().upper())}</FLD>"
        "</GRP>"
        "</PARAM>"
    )
