from __future__ import annotations

import xml.etree.ElementTree as ET
from html import unescape

from .common import Source, SourceError
from ..models import Item

DEFAULT_URL = "https://www.regjeringen.no/no/rss/Rss/2581966/"


class RegjeringenSource(Source):
    def __init__(self, config, *args, **kwargs):
        super().__init__(config, *args, **kwargs)
        self.allow_empty = config.options.get("allow_empty", False)
        if not isinstance(self.allow_empty, bool):
            raise ValueError("Government RSS allow_empty must be true or false")

    def fetch(self) -> list[Item]:
        urls = self.config.urls or (DEFAULT_URL,)
        items: list[Item] = []
        for url in urls:
            response = self.get(url)
            try:
                root = ET.fromstring(response.content)
            except ET.ParseError as exc:
                raise SourceError("invalid Regjeringen RSS") from exc
            channels = root.findall("./channel")
            if root.tag != "rss" or len(channels) != 1:
                raise SourceError("Government RSS response is missing its channel")
            nodes = channels[0].findall("./item")
            if len(nodes) != len(root.findall(".//item")):
                raise SourceError("Government RSS contains items outside its channel")
            if not nodes and not self.allow_empty:
                raise SourceError("Government RSS returned no items")
            for node in nodes:
                title = _text(node, "title")
                link = _text(node, "link")
                guid = _text(node, "guid") or link
                if not title or not guid:
                    raise SourceError("Government RSS contains a malformed item")
                categories = [c.text.strip() for c in node.findall("category") if c.text and c.text.strip()]
                description = unescape(_text(node, "description"))
                items.append(Item(
                    source_id=self.config.id,
                    key=guid,
                    title=title,
                    url=link or guid,
                    published=_text(node, "pubDate") or None,
                    text=description,
                    metadata={"categories": " | ".join(categories)},
                ))
        return items


def _text(node: ET.Element, tag: str) -> str:
    child = node.find(tag)
    return (child.text or "").strip() if child is not None else ""
