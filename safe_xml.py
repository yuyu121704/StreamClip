"""Read XML supplied by external services without accepting document types."""

import xml.etree.ElementTree as ET


class _NoDTD(ET.TreeBuilder):
    def doctype(self, name, public_id, system_id):
        raise ValueError("XML 不允许包含 DTD")


def parse_public_xml(data: bytes) -> ET.Element:
    return ET.fromstring(data, parser=ET.XMLParser(target=_NoDTD()))
