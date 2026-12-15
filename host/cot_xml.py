"""Tracker's bounded parser for CoT XML datagrams and TAK detail fragments."""
import re
import xml.etree.ElementTree as ET

MAX_COT_BYTES = 8192
_DECLARATION = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.I)


def parse_cot_xml(data, *, detail_fragment=False):
    if len(data) > MAX_COT_BYTES:
        raise ValueError("CoT XML exceeds the datagram limit")
    xml = data.decode('utf-8-sig')
    if '\0' in xml or _DECLARATION.search(xml):
        raise ValueError("Unsupported CoT XML declaration or encoding")
    if detail_fragment:
        xml = '<detail>' + xml + '</detail>'
    return ET.fromstring(xml)
